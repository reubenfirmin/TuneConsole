"""Independent normal HTTP capture and scheduled journal publication."""
import json
import re
import threading
from time import monotonic

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.home_fixture_support import without_metadata_providers
from tests.rec.test_compact_choice_capture import prepared
from tests.test_into_recently_route import NOW, _prepare_usable_stories
from yt_playlist.core import playback_feedback
from yt_playlist.core.evidence_ledger import EvidenceLedger
from yt_playlist.core.onboarding_progress import MAIN_PATH
from yt_playlist.rec import choice_evidence
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.usefixtures('without_metadata_providers')


def test_http_album_choice_projects_through_scheduled_reader_and_local_finalizers(
        file_backed_store, monkeypatch, record_property):
    store = file_backed_store
    identity = store.accounts.upsert_account('main', None, True)
    store.onboarding_progress.record(999, usable=MAIN_PATH, setup_complete=True)
    prepared(store)
    app = create_app(store, lambda: {identity: FakeClient()},
                     now_fn=lambda: 1000., background_work=False)
    ctx = app.state.ctx
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    phases, writes = [], []
    drain, put = playback_feedback.drain, EvidenceLedger.put

    def observe_drain(current, **kwargs):
        phases.append({'phase': 'before', 'query_only': current.conn.execute(
            'PRAGMA query_only').fetchone()[0], 'thread': threading.get_ident()})
        if not entered.is_set():
            entered.set()
            assert release.wait(10), 'Reviewer did not release the controlled journal hold'
        result = drain(current, **kwargs)
        phases.append({'phase': 'after', 'query_only': current.conn.execute(
            'PRAGMA query_only').fetchone()[0], 'thread': threading.get_ident()})
        finished.set()
        return result

    def observe_put(ledger, kind, *args, **kwargs):
        if kind in ('opportunity', 'response'):
            writes.append({'kind': kind, 'query_only': store.conn.execute(
                'PRAGMA query_only').fetchone()[0], 'thread': threading.get_ident()})
        return put(ledger, kind, *args, **kwargs)

    monkeypatch.setattr(playback_feedback, 'drain', observe_drain)
    monkeypatch.setattr(EvidenceLedger, 'put', observe_put)
    try:
        with TestClient(app, base_url='http://localhost') as client:
            page = client.get('/?panel=album-choices&fragment=true')
            assert page.status_code == 200, page.text
            assert entered.wait(5), 'HTTP capture did not wake the scheduled journal'
            offers = re.findall(r'data-choice-opportunity="([^"]+)"', page.text)
            assert len(offers) >= 4 and len(set(offers)) == 1
            opportunity = offers[0]
            held = choice_evidence.opportunity(store, opportunity)
            assert len(held['options']) == 4
            option = held['options'][0]['id']
            pending = next(row for row in store.choice_capture.file.rows(kind='choice_offer')
                           if row['body']['data']['record']['id'] == opportunity)
            assert set(pending['body']) == {'data'}
            assert store.rec_ledger.evidence().get('opportunity', opportunity) is None
            for kind in ('visible', 'choice'):
                response = client.post('/home/listening-response', json={
                    'opportunity_id': opportunity, 'option_id': option, 'kind': kind})
                assert response.status_code == 204, response.text
            release.set()
            assert finished.wait(5), 'Scheduled journal did not finish its first batch'
            deadline = monotonic() + 5
            while store.choice_capture.pending() and monotonic() < deadline:
                finished.clear()
                finished.wait(.01)
            assert not store.choice_capture.pending()
            ledger = store.rec_ledger.evidence()
            assert ledger.get('opportunity', opportunity)['options'] == held['options']
            responses = [row for row in ledger.records('response')
                         if row['opportunity_id'] == opportunity]
            assert sorted(row['kind'] for row in responses) == ['choice', 'visible']
            assert all(row['option_id'] == option for row in responses)
            assert phases and all(row['query_only'] == 1 for row in phases), phases
            assert writes and all(row['query_only'] == 0 for row in writes), writes
            reader_threads = {row['thread'] for row in phases}
            writer_threads = {row['thread'] for row in writes}
            assert reader_threads and len(writer_threads) == 1
            assert reader_threads.isdisjoint(writer_threads)
            record_property('observed', json.dumps({'entry': 'GET /?panel=album-choices&fragment=true',
                'responses': [row['kind'] for row in responses], 'options': len(held['options']),
                'single_body': True, 'drain_phases': phases, 'local_publications': writes,
                'controlled': 'earned access, prepared twelve-album pool, first drain held'}))
    finally:
        release.set()


def test_visible_story_http_capture_projects_once_on_the_scheduled_writer(
        file_backed_store, monkeypatch, record_property):
    store = file_backed_store
    account = store.accounts.upsert_account('main', None, True)
    store.onboarding_progress.record(NOW - 1, usable=MAIN_PATH, setup_complete=True)
    _prepare_usable_stories(store, monkeypatch, 3)
    app = create_app(store, lambda: {account: FakeClient()},
                     now_fn=lambda: NOW, background_work=False)
    phases, writes = [], []
    progressed = threading.Event()
    drain = playback_feedback.drain
    owner = type(store.rec_ledger)
    record = owner.record_story_views

    def observe_drain(current, **kwargs):
        phases.append({'query_only': current.conn.execute('PRAGMA query_only').fetchone()[0],
                       'thread': threading.get_ident()})
        result = drain(current, **kwargs)
        phases.append({'query_only': current.conn.execute('PRAGMA query_only').fetchone()[0],
                       'thread': threading.get_ident()})
        progressed.set()
        return result

    def observe_story(ledger, subjects, now):
        writes.append({'subjects': sorted(subjects), 'query_only': store.conn.execute(
            'PRAGMA query_only').fetchone()[0], 'thread': threading.get_ident()})
        return record(ledger, subjects, now)

    monkeypatch.setattr(playback_feedback, 'drain', observe_drain)
    monkeypatch.setattr(owner, 'record_story_views', observe_story)
    with TestClient(app, base_url='http://localhost') as client:
        for _ in range(2):
            page = client.get('/home/into-recently')
            assert page.status_code == 200, page.text
            assert len(page.context['groups']) == 3
        assert store.rec_ledger.story_views() == {}
        for subjects in (['artist:Band'], ['artist:Band', 'artist:Unknown'], ['artist:Band']):
            response = client.post('/home/into-recently/impressions', json={'subjects': subjects})
            assert response.status_code == 204
        deadline = monotonic() + 5
        while store.playback_feedback.pending() and monotonic() < deadline:
            progressed.clear()
            progressed.wait(.01)
        assert not store.playback_feedback.pending()
        assert store.rec_ledger.story_views() == {'artist:Band': {'views': 1, 'last_shown': NOW}}
        assert phases and all(row['query_only'] == 1 for row in phases)
        assert writes and all(row['query_only'] == 0 for row in writes), writes
        assert all(row['subjects'] == ['artist:Band'] for row in writes), writes
        reader_threads = {row['thread'] for row in phases}
        writer_threads = {row['thread'] for row in writes}
        assert reader_threads and len(writer_threads) == 1
        assert reader_threads.isdisjoint(writer_threads)
        record_property('observed', json.dumps({'entry': 'POST /home/into-recently/impressions',
            'visible_views': store.rec_ledger.story_views(), 'read_scope': phases, 'writes': writes,
            'polls_add_no_views': True, 'unknown_ignored': True,
            'controlled': 'three prepared artist stories and earned access'}))
