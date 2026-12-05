"""Independent HTTP capture across preparation replacement and process restart."""
from copy import deepcopy
from contextlib import closing
import json
import re
import sqlite3

from fastapi.testclient import TestClient
import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import album_choice_capture, fao, playback_feedback
from yt_playlist.core.activity import Activity
from yt_playlist.core.migrations import regular
from yt_playlist.core.store import Store
from yt_playlist.rec import album_choices, choice_evidence
from yt_playlist.web.app import create_app


def test_held_album_http_response_survives_restart_and_replaced_preparation(monkeypatch):
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    now = report['managed_library']['created_at'] + 1
    store, client, ctx = None, None, None

    def stop():
        if client is not None:
            client.close()
        if ctx is not None:
            ctx.work.coordinator.shutdown()
            assert ctx.work.coordinator.join(10)
            ctx.rec_worker.preparation.close()
        if store is not None:
            store.conn.close()

    try:
        store = Store(path)
        store.init_schema()
        prepared = album_choices.load(store, now)
        assert prepared and len(prepared['items']) >= 4
        app = create_app(store, dict, now_fn=lambda: now, background_work=False)
        ctx, client = app.state.ctx, TestClient(app, base_url='http://127.0.0.1')
        # Keep the writer unavailable to journal projection until after restart.
        # HTTP capture and the coordinator itself remain production components.
        store.choice_capture.wake = lambda: None
        response = client.get('/?panel=album-choices&fragment=true')
        assert response.status_code == 200
        identities = re.findall(r'data-choice-opportunity="([^"]+)"', response.text)
        assert len(identities) >= 4 and len(set(identities)) == 1
        identity = identities[0]
        expected = deepcopy(choice_evidence.opportunity(store, identity)['options'])
        option = expected[0]['id']
        for kind in ('visible', 'open'):
            assert client.post('/home/listening-response', json={
                'opportunity_id': identity, 'option_id': option, 'kind': kind,
            }).status_code == 204
        assert store.rec_ledger.evidence().get('opportunity', identity) is None
        offer = next(row for row in store.choice_capture.file.rows(kind='choice_offer')
                     if row['body']['data']['record']['id'] == identity)
        assert set(offer['body']) == {'data'}
        size = len(json.dumps(offer, separators=(',', ':')).encode())
        assert size < 3072

        # A controlled new publication must differ from the menu already held.
        replacement = deepcopy(prepared['items'])
        changed = next(item for item in replacement if item['browse_id'] == option)
        changed['title'] = 'Replacement preparation: different title'

        def publish_replacement():
            pool = store.rec_ledger.evidence().artifact(album_choice_capture.pool(replacement))
            payload = {key: value for key, value in prepared.items() if key != 'items'}
            store.rec_proposals.put_proposals('album_prepared',
                {**payload, 'album_pool': pool, 'built_at': now + 1}, now + 1)

        ctx.work.command(publish_replacement)
        assert choice_evidence.opportunity(store, identity)['options'] == expected
        pending = list(store.choice_capture.file.rows())
        assert pending
        stop()
        store, client, ctx = None, None, None

        store = Store(path)
        store.init_schema()
        assert list(store.choice_capture.file.rows()) == pending
        assert choice_evidence.opportunity(store, identity)['options'] == expected
        current = album_choices.load(store, now + 30)
        assert next(item for item in current['items'] if item['browse_id'] == option)['title'] == changed['title']
        app = create_app(store, dict, now_fn=lambda: now + 30, background_work=False)
        ctx, client = app.state.ctx, TestClient(app, base_url='http://127.0.0.1')
        store.choice_capture.wake = lambda: None
        assert client.post('/home/listening-response', json={
            'opportunity_id': identity, 'option_id': option, 'kind': 'choice',
        }).status_code == 204
        while store.choice_capture.pending():
            assert ctx.work.command(playback_feedback.drain, store, limit=256) > 0
        ledger = store.rec_ledger.evidence()
        held = ledger.get('opportunity', identity)
        assert held['options'] == expected
        assert held['observed_at'] == now
        responses = [event for event in ledger.records('response') if event['opportunity_id'] == identity]
        assert {event['kind'] for event in responses} == {'visible', 'open', 'choice'}
        assert all(event.get('option_id') == option for event in responses)
        assert next(event for event in responses if event['kind'] == 'choice')['at'] == now + 30
        report.update(home_status=response.status_code, opportunity=identity,
            options=len(expected), whole_offer_bytes=size, pending_before_restart=len(pending),
            original_menu_preserved=True, replacement_pool_changed=True,
            restart_preserved_exact_journal=True, responses=responses, pending_after=0,
            schema=store.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0])
        report_file('held-album-http-restart-review.json').write_text(json.dumps(report, indent=2) + '\n')
    finally:
        stop()


def test_pending_old_album_capture_retries_normal_migration_without_advancing_history(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store, work = Store(path), None
    try:
        # Stop the ordinary upgrade at its real preceding version, without
        # deleting history or synthesizing a replacement database.
        with monkeypatch.context() as patch:
            patch.setattr(regular, 'CHANGES', regular.CHANGES[:281])
            store.init_schema()
        assert store.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == 281
        payload = store.rec_proposals.get_proposals('album_prepared')
        assert payload and len(payload['items']) >= 4
        expected = [{**item, 'id': item['browse_id'], 'position': index + 1}
                    for index, item in enumerate(payload['items'][:4])]
        now = report['managed_library']['created_at'] + 1
        identity = choice_evidence.present(store, 'albums', expected, now,
            context=payload['context'], window='before-upgrade')
        assert identity
        assert choice_evidence.respond(store, identity, 'choice', now + 1,
            option_id=expected[0]['id'])
        offer = next(row for row in store.choice_capture.file.rows(kind='choice_offer')
                     if row['body']['data']['record']['id'] == identity)
        data = offer['body']['data']
        offer['body'].update(opportunity=deepcopy(data['record']), context=deepcopy(data['context']))
        store.choice_capture.file._publish(offer)
        fao.write(store.choice_capture.file.version, fao.Content(b'2', durable=True))
        before = [(row['capture_id'], row['sequence'], row['observed_at'])
                  for row in store.choice_capture.file.rows()]
        store.conn.close()

        store = Store(path)
        publish = store.choice_capture.file._publish

        def interrupted(row):
            if row['kind'] == 'choice_offer' and row['body']['data']['record'].get('album_pool'):
                raise OSError('review interruption during compact album conversion')
            return publish(row)

        with monkeypatch.context() as patch:
            patch.setattr(store.choice_capture.file, '_publish', interrupted)
            with pytest.raises(OSError, match='review interruption'):
                store.init_schema()
        # Failed startup closes its connection; inspect the saved history through
        # a fresh native reader before allowing a later startup to retry.
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as reader:
            assert reader.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == 281
        store.conn.close()

        store = Store(path)
        store.init_schema()
        assert store.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == 282
        assert [(row['capture_id'], row['sequence'], row['observed_at'])
                for row in store.choice_capture.file.rows()] == before
        assert all(set(row['body']) == {'data'} for row in store.choice_capture.file.rows())
        assert fao.read(store.choice_capture.file.version).bytes == b'3'
        assert not store.choice_capture.file.path.exists()
        assert choice_evidence.opportunity(store, identity)['options'] == expected
        work = Activity()
        work.coordinator.writer = store
        while store.choice_capture.pending():
            assert work.command(playback_feedback.drain, store, limit=256) > 0
        held = store.rec_ledger.evidence().get('opportunity', identity)
        assert held['options'] == expected
        events = [event for event in store.rec_ledger.evidence().records('response')
                  if event['opportunity_id'] == identity]
        assert len(events) == 1 and events[0]['kind'] == 'choice'
        assert events[0]['at'] == now + 1 and events[0]['option_id'] == expected[0]['id']
        report.update(interrupted_schema=281, retried_schema=282, captures=len(before),
            original_identity_order_time_preserved=True, original_options_preserved=True,
            legacy_envelope_removed=True, coordinator_projection=True)
        report_file('pending-album-migration-review.json').write_text(json.dumps(report, indent=2) + '\n')
    finally:
        if work is not None:
            work.coordinator.shutdown()
            assert work.coordinator.join(10)
        store.conn.close()
