"""Focused regression tests for live defects #2317, #2318, and #2319."""
import asyncio
import logging
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from yt_playlist.core.activity import Activity
from yt_playlist.core.worker_coordinator import BACKGROUND, WorkerCoordinator
from yt_playlist.providers import base, waterfall
from yt_playlist.rec import choice_evidence, home_prepared
from yt_playlist.web.app import create_app
from yt_playlist.web.radio_listening import RadioListening


def _run_on_background_request_read(store, fn):
    """Execute `fn()` inside a real background worker turn with active RequestRead."""
    coordinator = WorkerCoordinator(writer=store)
    coordinator.start()
    try:
        def turn():
            # Force the lazy RequestRead to open a pooled reader before calling `fn`.
            store.conn.execute('SELECT 1').fetchone()
            assert store._read_only
            return fn()
        return coordinator.submit(turn, name='test-bg-turn', priority=BACKGROUND).result(timeout=15)
    finally:
        coordinator.shutdown()
        assert coordinator.join(timeout=10)


def test_2317_playback_contexts_and_history_finalize_cleanly_from_request_read(store):
    account = store.accounts.upsert_account('Listener', None, True)
    store.tracks.upsert_track('vid-2317', 'Song', 'Artist', '', 180)
    store.playlists.upsert_playlist(account, 'PL-2317', 'Mix', 1, 'h', 100.0)

    def run():
        store.rec_ledger.playback.remember_album({
            'browse': 'MPREb_2317', 'playlist': 'PL-2317', 'videos': ['vid-2317'],
            'opportunity_id': 'opp-2317', 'action_id': 'act-2317', 'at': 100.0,
        })
        pending = store.rec_ledger.playback.album()
        assert pending is not None
        store.rec_ledger.playback.bind_album(pending, account)
        store.rec_ledger.playback.bind_choice(
            account, 'PL-2317', 'vid-2317', 'opp-2317', 'opt-1', 105.0, 3600.0,
        )
        store.history.retain_spotify_sources(account, [{
            'spotify_uri': 'spotify:track:abc', 'title': 'Song', 'artist': 'Artist',
            'album': 'Album', 'duration_s': 180,
        }])
        store.history.record_play_event(account, 'song::artist', 'vid-2317', 110.0, playlist_ytm_id='PL-2317')
        store.playlist_recipes.set_recipe('PL-2317', {'kind': 'mix', 'name': 'Test'}, 110.0)
        store.playlist_recipes.set_cluster_canvas('PL-2317', '{"nodes":[]}', 110.0)
        home_prepared.record_visit(store, 115.0, ('wheelhouse',))
        store.rec_model.apply_rating_feedback(
            {'song::artist': SimpleNamespace(status='LIKE', observed_at=115.0, source='live',
                                             provenance='live', action_id='act-r1',
                                             active_accounts=1, explicit=True)},
            dislike_seconds=86400,
        )
        store.rec_model.unban('song::artist', 120.0)
        return True

    assert _run_on_background_request_read(store, run) is True
    assert store.rec_ledger.playback.choice(account, 'PL-2317', 'vid-2317', 106.0, 3600.0) is not None
    assert store.playlist_recipes.get_recipe('PL-2317') is not None


def test_2317_enrichment_waterfall_subject_guard_runs_on_writer_under_request_read(store, monkeypatch):
    tid = store.tracks.upsert_track('vid-enr-2317', 'Track', 'Band', '', 200)
    track = dict(store.tracks.track_for_waterfall(tid))
    track['provider_jobs'] = ['musicbrainz']

    class FakeProvider:
        name = 'musicbrainz'
        label = 'MusicBrainz'
        def available(self, st):
            return True
        def tripped(self):
            return False
        def probe(self, item, st):
            return base.EnrichmentResult(
                'musicbrainz', {'year': '2020', 'genre': 'Rock'}, genre_tags=('rock',),
            )

    events = []
    def run():
        return waterfall.run_waterfall(
            store, [track], [{'name': 'musicbrainz', 'label': 'MusicBrainz', 'enabled': True}],
            on_progress=events.append, registry={'musicbrainz': FakeProvider()},
            include_artwork=False, now_fn=lambda: 1000.0,
        )

    done = _run_on_background_request_read(store, run)
    assert done == [tid], events
    genre, year = store.tracks.get_track_enrichment(tid)
    assert year == '2020'


def test_2317_taste_experiment_profile_routes_do_not_hold_reader_lock(store):
    from yt_playlist.controllers.taste_experiments import TasteExperiments

    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        saved = client.post('/taste/experiment-profiles', data={'name': 'Clean Run'})
        assert saved.status_code == 200
        assert 'Clean Run' in saved.text
        profiles = TasteExperiments(store.settings, store.rec_model).profiles()
        assert len(profiles) == 1
        identity = next(iter(profiles))
        deleted = client.delete(f'/taste/experiment-profiles/{identity}')
        assert deleted.status_code == 200
        assert not TasteExperiments(store.settings, store.rec_model).profiles()


def test_2318_radio_seen_with_advancing_clock_never_precedes_opportunity(store, caplog):
    ticks = iter([1000.001, 1000.002, 1000.003, 1000.004, 1000.005, 1000.006])
    now_fn = lambda: next(ticks)
    from threading import RLock

    policy = SimpleNamespace(metadata_tracks=lambda *args: [])
    listening = RadioListening(store, policy, RLock(), now_fn)

    track = {'key': 'song::artist', 'video_id': 'vid-2318', 'title': 'Song', 'artist': 'Artist',
             '_radio_mode': 'wheelhouse'}
    branch = {'id': 'branch-1', 'slot': 0, 'active': True, 'label': 'Lane', 'artists': ['Artist'],
              'tracks': [track]}
    directions = SimpleNamespace(
        menu_id='menu-2318', exposure_id='exp-2318', revision=1, active=0,
        recurring_offer=None,
        public=lambda _heard, transition=None: [branch],
    )
    candidates = SimpleNamespace(
        choice_context={}, tuning={}, now_posterior={}, now_sampled_at=None, axes={},
    )
    session = SimpleNamespace(
        episode_id='ep-2318', directions=directions, transition=None,
        seen_menus=set(), candidates=candidates, heard=[], journal=[],
        candidate_view=lambda: [], history_view=lambda: SimpleNamespace(tracks=[], heard=[], furthest=0),
    )

    with caplog.at_level(logging.WARNING):
        result, _keys = listening.seen(session, 'menu-2318')

    assert result == {'ok': True}
    assert not any('precedes its opportunity' in r.getMessage() or (r.exc_info and 'precedes its opportunity' in str(r.exc_info[1]))
                   for r in caplog.records)
    offer = store.choice_capture.get('exp-2318') or store.rec_ledger.evidence().get('opportunity', 'exp-2318')
    assert offer is not None
    # Both the offer and the 'visible' response were captured cleanly without rejection.
    assert store.choice_capture.pending() >= 2
    assert offer['at'] == 1000.001
    assert session.journal[0]['at'] == offer['at']


def test_2319_audio_vibes_diagnostic_asgi_client_disconnect_returns_499_without_error(store, caplog):
    app = create_app(store, dict, background_work=False)
    sent = []
    messages = iter([
        {'type': 'http.request', 'body': b'{"page_id":"p1"', 'more_body': True},
        {'type': 'http.disconnect'},
    ])

    async def receive():
        return next(messages, {'type': 'http.disconnect'})

    async def send(message):
        sent.append(message)

    scope = {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'http_version': '1.1',
        'method': 'POST',
        'scheme': 'http',
        'path': '/audio-vibes/diagnostics',
        'raw_path': b'/audio-vibes/diagnostics',
        'query_string': b'',
        'headers': [
            (b'host', b'127.0.0.1'),
            (b'origin', b'http://127.0.0.1'),
            (b'content-type', b'application/json'),
        ],
        'client': ('127.0.0.1', 12345),
        'server': ('127.0.0.1', 80),
    }

    caplog.clear()
    with caplog.at_level(logging.ERROR):
        asyncio.run(app(scope, receive, send))

    starts = [msg for msg in sent if msg['type'] == 'http.response.start']
    assert starts and starts[0]['status'] == 499
    assert not caplog.records
