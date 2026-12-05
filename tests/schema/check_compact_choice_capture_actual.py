"""Measure real menus and exercise journal publication in a private library."""
from contextlib import closing
import json
import re
from statistics import median

from fastapi.testclient import TestClient
import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import album_choice_capture, playback_feedback
from yt_playlist.core.store import Store
from yt_playlist.rec import album_choices, choice_evidence
from yt_playlist.web.app import create_app


def test_actual_menu_capture_size_and_worker_projection(monkeypatch):
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        ledger = store.rec_ledger.evidence()
        now = report['managed_library']['created_at'] + 1
        payload = album_choices.load(store, now)
        assert payload and len(payload['items']) >= 4
        assert 'items' not in store.rec_proposals.get_proposals('album_prepared')
        app = create_app(store, dict, now_fn=lambda: now, background_work=False)
        ctx = app.state.ctx
        store.choice_capture.wake = lambda: None
        client = TestClient(app)
        try:
            response = client.get('/?panel=album-choices&fragment=true')
            assert response.status_code == 200
            identities = re.findall(r'data-choice-opportunity="([^"]+)"', response.text)
            assert identities and len(set(identities)) == 1
            visible = identities[0]
            held = choice_evidence.opportunity(store, visible)
            expected = held['options']
            assert all(option.get('title') for option in expected)
            assert choice_evidence.respond(store, visible, 'choice', now + 1, option_id=expected[0]['id'])

            # Use the same retained population as the earlier size measurement.
            keys = [json.loads(owner)[1] for owner, in store.conn.execute(
                "SELECT owner_id FROM collection_file_writes WHERE kind='listening-evidence' "
                "AND selected=1 AND owner_id->>0='opportunity' ORDER BY file_address DESC LIMIT 1024")]
            sizes = {'albums': [], 'mixes': []}
            for identity in keys:
                offer = ledger.get('opportunity', identity)
                if not offer or offer['format'] not in sizes or len(sizes[offer['format']]) >= 32:
                    continue
                context = ledger.get('artifact', offer['context'])
                if context is None:
                    continue
                options = offer['options']
                if offer['format'] == 'albums':
                    original = [{key: value for key, value in option.items() if key not in {'position', 'hypothesis'}}
                                for option in options]
                    pool = ledger.artifact(album_choice_capture.pool(original))
                    context = {'artifact': offer['context'], 'album_pool': pool,
                               'album_menu': context.get('album_menu', {})}
                else:
                    options = store.rec_ledger.expand_mix_options(options)
                oid = choice_evidence.issue(store, offer['format'], options, now + 2,
                    context=context, recurring=offer.get('recurring'))
                row = next(row for row in store.choice_capture.file.rows(kind='choice_offer')
                           if row['body']['data']['record']['id'] == oid)
                assert set(row['body']) == {'data'}
                sizes[offer['format']].append(len(json.dumps(row, separators=(',', ':')).encode()))
            assert sizes['albums'] and sizes['mixes']
            assert max(sizes['albums']) < 3072
            ctx.work.command(playback_feedback.drain, store, limit=256)
            assert store.choice_capture.pending() == 0
            assert choice_evidence.opportunity(store, visible)['options'] == expected
            assert any(event['opportunity_id'] == visible and event['kind'] == 'choice'
                       for event in ledger.records('response'))
            report.update(offers={kind: {'count': len(values), 'min_bytes': min(values),
                'median_bytes': median(values), 'max_bytes': max(values)} for kind, values in sizes.items()},
                home_status=response.status_code, album_options=len(expected),
                worker_projection=True, pending=store.choice_capture.pending(),
                schema=store.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0])
        finally:
            client.close()
            ctx.work.coordinator.shutdown()
            assert ctx.work.coordinator.join(10)
            ctx.rec_worker.preparation.close()
        report_file('compact-choice-capture.json').write_text(json.dumps(report, indent=2) + '\n')
