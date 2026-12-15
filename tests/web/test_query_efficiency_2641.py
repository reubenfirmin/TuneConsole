"""Regression tests for #2641 query efficiency, lightweight projections, and caching."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from tests.web_support import _client
from yt_playlist.controllers.album_menu import AlbumMenu
from yt_playlist.controllers.playback_commands import PlaybackCommands
from yt_playlist.controllers.road_trip_drafts import RoadTripDrafts
from yt_playlist.controllers.tv_commands import TVCommands
from yt_playlist.controllers.tv_queries import playlist_items
from yt_playlist.core import fao
from yt_playlist.core.onboarding_progress import OnboardingProgress
from yt_playlist.rec import home_themes, tv, tv_artwork
from yt_playlist.web.app import create_app


def test_2641_playlist_cells_feedback_share_and_tv_event_skip_full_playlist_detail(store, monkeypatch):
    acct = store.accounts.upsert_account('main', None, True)
    pid = store.playlists.upsert_playlist(acct, 'PLTV', 'TV List', 2, 'h', 1.0)
    e1 = store.tracks.upsert_track('v1', 'One', 'Artist A', None, 120, True)
    e2 = store.tracks.upsert_track('v2', 'Two', 'Artist B', None, 150, True)
    store.playlists.set_playlist_tracks(pid, [e1, e2])
    scope_id = store.playlists.get_playlist(pid).playlist_scope_id
    store.playlist_recipes.set_recipe(scope_id, {'media': 'video', 'videos': []}, 100.0)

    app = create_app(store, lambda: {}, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        monkeypatch.setattr(
            store.charts, 'playlist_tracks_detail',
            lambda *a, **kw: pytest.fail('full playlist_tracks_detail must not run'),
        )
        from yt_playlist.web.context import Ctx

        queries = Ctx.playlist_queries(app.state.ctx)
        assert len(queries.cells(pid)['cells']) == 2
        pl, shared = queries.share(pid)
        assert pl.id == pid and [t['video_id'] for t in shared] == ['v1', 'v2']
        assert queries.heading(pid)['pl'].id == pid

        tv_cmd = app.state.ctx.tv_commands()
        assert tv_cmd.event(pid, {'kind': 'tick', 'video_id': 'v1', 'position': '10'}) == {'ok': True}

        # TV playlist_items batches artist artwork lookups instead of N+1 calls.
        calls = 0
        orig_present = store.discovery.present_home_tiles

        def counting_tiles(albums, artists, **kw):
            nonlocal calls
            calls += 1
            return orig_present(albums, artists, **kw)

        store.artists.ensure_artist('Artist A')
        store.artists.ensure_artist('Artist B')
        monkeypatch.setattr(store.discovery, 'present_home_tiles', counting_tiles)
        with store.read_view() as reader:
            _, items = playlist_items(reader, pid, artwork=True, images_many=tv_artwork.images_many)
        assert len(items) == 2
        assert calls <= 1


def test_2641_track_empty_playlists_and_history_204_skip_heavy_scans(store, monkeypatch):
    acct = store.accounts.upsert_account('main', None, True)
    e1 = store.tracks.upsert_track('v-hist', 'Track Hist', 'Artist', 'Album', 180, True)
    subj = store.tracks.catalog_subject(e1)
    rid = subj['recording_id']
    store.history.record_play_event(acct, subj['identity_key'], 'v-hist', 500.0)

    app = create_app(store, lambda: {}, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        sql_log = []
        store.conn.set_trace_callback(sql_log.append)
        try:
            res = client.get(f'/track/recording/{rid}')
        finally:
            store.conn.set_trace_callback(None)
        assert res.status_code == 200
        assert not any('playlist_contexts' in q for q in sql_log)

        full = client.get(f'/track/recording/{rid}/history')
        assert full.status_code == 200

        version = store.tracks.track_play_ledger_version(rid)
        monkeypatch.setattr(
            store.tracks, 'recording_detail',
            lambda *a, **kw: pytest.fail('unchanged history poll must not call recording_detail'),
        )
        monkeypatch.setattr(
            store.tracks, 'track_play_ledger',
            lambda *a, **kw: pytest.fail('unchanged history poll must not call track_play_ledger'),
        )
        unchanged = client.get(f'/track/recording/{rid}/history', params={'v': version})
        assert unchanged.status_code == 204


def test_2641_search_omni_prefilters_in_sql_before_python_udf(store, monkeypatch):
    for i in range(15):
        store.tracks.upsert_track(f'vid-{i}', f'Unrelated Song {i}', f'Artist {i}', 'LP', 180, True)
    store.tracks.upsert_track('vid-hit', 'Crimson Sky', 'Target Band', 'LP', 200, True)
    store.tracks.upsert_track('vid-acc', 'Beyoncé', 'Solange', 'LP', 200, True)
    store.tracks.upsert_track('vid-apo', "Don't Look Back", 'Oasis', 'LP', 200, True)

    from yt_playlist.repos import search as search_mod

    udf_calls = 0
    orig_score = search_mod.match_score

    def counted_score(query, title, artist):
        nonlocal udf_calls
        udf_calls += 1
        return orig_score(query, title, artist)

    monkeypatch.setattr(search_mod, 'match_score', counted_score)

    hits = store.search.repository.song_matches('crimson', limit=10)
    assert [h['vid'] for h in hits] == ['vid-hit']
    # Filtered out the 15 plain unrelated tracks (evaluated only target + non-ASCII/apostrophe rows).
    assert udf_calls <= 8

    assert [h['vid'] for h in store.search.repository.song_matches('beyonce', limit=10)] == ['vid-acc']
    assert [h['vid'] for h in store.search.repository.song_matches('dont', limit=10)] == ['vid-apo']
    assert store.search.repository.song_matches('   ', limit=10) == []


def test_2641_onboarding_cache_tuning_cache_album_menu_and_playback_dedupe(store, tmp_path, monkeypatch):
    import threading

    prog = OnboardingProgress(tmp_path, threading.RLock())
    prog.record(100.0, facts={'artists_required': False}, usable=('first',))

    read_calls = 0
    orig_fao_read = fao.read

    def counting_fao_read(*a, **kw):
        nonlocal read_calls
        read_calls += 1
        return orig_fao_read(*a, **kw)

    monkeypatch.setattr(fao, 'read', counting_fao_read)
    assert prog.read()['facts']['artists_required'] is False
    assert prog.read()['usable'] == ['first']
    assert read_calls == 0  # record() populated the stat-keyed cache

    prog_cold = OnboardingProgress(tmp_path, threading.RLock())
    assert prog_cold.read()['facts']['artists_required'] is False
    assert prog_cold.read()['usable'] == ['first']
    assert read_calls == 1

    prog_cold.record(200.0, facts={'albums': True}, usable=('albums',))
    assert prog_cold.read()['facts']['albums'] is True
    assert read_calls == 1  # record() reused and updated cache in place

    # External write changes file stat and invalidates the cache on the next read().
    OnboardingProgress(tmp_path, threading.RLock()).record(300.0, facts={'discover_ready': True})
    assert prog_cold.read()['facts']['discover_ready'] is True
    assert prog_cold.read()['facts']['discover_ready'] is True
    assert read_calls == 3  # +1 for external record's cold read, +1 for cache miss, +0 for repeat read

    # AlbumMenu.note finds album inside opportunity without calling full prepared().
    prepared_fn = Mock(side_effect=AssertionError('prepared() should not run when album is in opportunity'))
    menu = AlbumMenu(
        proposals=Mock(proposal_fields=Mock(return_value={})),
        notes=Mock(capture_request=Mock(return_value=set())),
        ledger=Mock(), genres=Mock(), settings=Mock(),
        prepared=prepared_fn, current=lambda: [], epoch=lambda: 1,
        tuning=lambda now: {'genres': [], 'remaining': 0, 'values': {}},
        defaults=lambda: {}, excluded=lambda ep: set(), select=lambda *a, **kw: ([], [], {}),
        listening=lambda ids: {}, read_notes=lambda album: [],
        present=lambda *a, **kw: None, close=lambda *a, **kw: None,
        opportunity=lambda oid: {'format': 'albums', 'options': [{'browse_id': 'MPRE-1', 'title': 'Alb', 'artist': 'Art'}]},
        capture=Mock(), worker_available=False, logger=Mock(),
    )
    res = menu.note('MPRE-1', 100.0, opportunity='opp-1')
    assert res is not None and res['a']['browse_id'] == 'MPRE-1'
    prepared_fn.assert_not_called()

    # PlaybackCommands.status avoids duplicate playback_context_entries call when album matches.
    app = create_app(store, lambda: {}, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1'):
        cmd = app.state.ctx.playback_commands()
        entry_calls = 0

        def fake_entries(*a, **kw):
            nonlocal entry_calls
            entry_calls += 1
            return [{'video_id': 'v1', 'title': 'Song', 'artist': 'Art', 'album_browse_id': 'MPRE-1',
                     'album_id': 1, 'recording_id': 1}]

        monkeypatch.setattr(store.collection, 'playback_context_entries', fake_entries)
        monkeypatch.setattr(
            app.state.ctx.bridge, 'now_playing',
            {'videoId': 'v1', 'title': 'Song', 'artist': 'Art', 'album_browse_id': 'MPRE-1'},
            raising=False,
        )
        cmd.player = SimpleNamespace(
            now_playing={'videoId': 'v1', 'title': 'Song', 'artist': 'Art', 'album_browse_id': 'MPRE-1'},
            now_playing_seen_at=None, resumable_player=None, resumable_player_seen_at=None, connected=False,
        )
        cmd.status()
        assert entry_calls == 1


def test_2641_tv_controls_and_road_trip_progress_fast_paths(store, monkeypatch):
    # TV status calculates eligible() once when exhausted, and TVCommands.controls() skips status().
    store.rec_proposals.put_proposals(tv.SURFACE, {
        'schema': tv.SCHEMA, 'at': 100.0, 'key': 'k', 'state': 'exhausted', 'attempted': [], 'items': [],
    }, 100.0)
    eligible_calls = 0
    orig_eligible = tv.eligible

    def counting_eligible(*a, **kw):
        nonlocal eligible_calls
        eligible_calls += 1
        return orig_eligible(*a, **kw)

    monkeypatch.setattr(tv, 'eligible', counting_eligible)
    status = tv.status(store, 100.0)
    assert status['ready'] is False
    assert eligible_calls == 1

    status_spy = Mock(side_effect=AssertionError('controls() must not invoke full status()'))
    tv_cmd = TVCommands(
        store.playlists, store.playlist_recipes, store.accounts, store.settings, store.tv, store.rec_proposals,
        contents=lambda *a, **kw: None, status=status_spy, queue=lambda **kw: [],
        preparation_message=lambda: None, cached=lambda: None, artwork=lambda a: ([], {}),
        request_artwork=lambda a: None, inspect=lambda *a: None, access=Mock(),
        start=lambda *a: None, refill=lambda *a: None, refresh=lambda: None,
        observe=lambda *a: None, player=None, paused=lambda: False, now=lambda: 100.0, logger=Mock(),
        max_minutes=lambda: 15, genre_options=lambda: [{'family': 'rock', 'label': 'rock'}],
    )
    controls = tv_cmd.controls()
    assert controls['max_minutes'] == 15
    status_spy.assert_not_called()

    # Road Trip /progress short-circuits on matching rev without view_with_measurement or recipe queries.
    from tests.road_trip_support import finish_draft, start_draft
    rid = store.road_trip.save_road_trip_recipe(None, 'Coast', 50, ['Artist'], [], 60, 1.0, familiarity_pct=50)
    draft_state = finish_draft(
        start_draft(store, store.road_trip.get_road_trip_recipe(rid), 1.0, 7), store, 1.0,
    )
    draft_state['revision'] = 'rev-1'
    store.road_trip.save_road_trip_draft(rid, draft_state, 1.0)
    saved = store.road_trip.get_road_trip_draft(rid)
    assert saved is not None
    stats = saved.get('stats') or {}
    expected_rev = (
        f"{int(bool(saved.get('building')))}:{saved.get('phase') or ''}:"
        f"{len(saved.get('done_inputs') or ())}:{len(saved.get('pending') or ())}:"
        f"{stats.get('own_count', 0)}:{stats.get('their_count', 0)}"
    )
    c = _client(store, lambda: {})

    monkeypatch.setattr(
        RoadTripDrafts, 'view_with_measurement',
        lambda *a, **kw: pytest.fail('unchanged /progress poll must skip view_with_measurement'),
    )
    monkeypatch.setattr(
        store.road_trip, 'get_road_trip_recipe',
        lambda *a, **kw: pytest.fail('unchanged /progress poll must skip recipe lookup'),
    )
    resp = c.get(f'/road_trip/draft/{rid}/progress', params={'rev': expected_rev})
    assert resp.status_code == 204

    # Discovery section scoping skips unused sections.
    from yt_playlist.rec import home_prepared
    calls = []
    orig_saved = store.collection.saved_album_ids
    orig_playable = store.discovery.playable_discoveries_by_keys

    def spy_saved(*a, **kw):
        calls.append('albums')
        return orig_saved(*a, **kw)

    def spy_tracks(*a, **kw):
        calls.append('tracks')
        return orig_playable(*a, **kw)

    monkeypatch.setattr(store.collection, 'saved_album_ids', spy_saved)
    monkeypatch.setattr(store.discovery, 'playable_discoveries_by_keys', spy_tracks)
    store.rec_proposals.put_proposals(home_prepared.DISCOVERY_SURFACE, {
        'schema': 1, 'discovery_albums': [{'browse_id': 'MPRE1', 'artist': 'A', 'title': 'T'}],
        'discovery_artists': [], 'discovery_tracks': [{'key': 'k1'}],
    }, 100.0)
    out = home_prepared.discovery(store, {}, 100.0, sections=('artists',))
    assert out['discovery_albums'] == [] and out['discovery_tracks'] == []
    assert calls == []
