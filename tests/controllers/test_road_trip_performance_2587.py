"""Regression checks for #2587 Road Trip single-pass normalization, taste_album_inputs, and reader isolation."""
from contextlib import contextmanager

from yt_playlist.composition import road_trip_composition
from yt_playlist.controllers.road_trip_transitions import RoadTripTransitions
from yt_playlist.core.worker_coordinator import WorkerCoordinator
from yt_playlist.rec.road_trip_ranking import TrackRanking


def test_stale_normalize_captures_pool_and_ranking_only_once():
    calls = {'inputs': 0, 'own': 0, 'axes': 0, 'ranking': 0, 'excluded': 0, 'version_policy': 0, 'recording_keys': 0}

    class SpyFacts:
        def version_policy(self):
            calls['version_policy'] += 1
            return {
                'confirmed_memberships': {'song|artist': ['work:1'], 'song_live|artist': ['work:1']},
                'destination_recordings': [],
                'membership_revision': 'rev-2',
            }

        def own(self, state, now):
            calls['own'] += 1
            return [{'key': 'song|artist', 'title': 'Song', 'artist': 'Artist',
                     'album': 'Album', 'thumbnail': '', 'video_id': 'vid_1', 'duration': 180,
                     'genre': 'Rock', 'family': 'Rock', 'year': 2020, 'decade': '2020',
                     'cluster_genre': 'Rock', 'plays': 2, 'fam': 0.5, 'source': 'mine',
                     'liked': False, 'score': 1.0}]

        def axes(self, state, own=()):
            calls['axes'] += 1
            return {}

        def families(self):
            return {}

        def ranking(self, state, own, now):
            calls['ranking'] += 1
            return TrackRanking()

        def excluded(self, state, now):
            calls['excluded'] += 1
            return frozenset()

        def recording_keys(self, state):
            calls['recording_keys'] += 1
            return {}

    @contextmanager
    def inputs():
        calls['inputs'] += 1
        yield SpyFacts()

    state = {
        'own_pct': 100,
        'familiarity_pct': 50,
        'target_minutes': 30,
        'seed': 7,
        'inputs': {'artists': [], 'genres': []},
        'targets': {'mine': {}, 'theirs': {}},
        'axes': {'mine': [], 'theirs': []},
        'pool': [],
        'picked': [
            {'source': 'mine', 'key': 'song|artist', 'video_id': 'vid_1',
             'title': 'Song', 'artist': 'Artist', 'duration': 180, 'genre': 'Rock', 'year': 2020},
            {'source': 'mine', 'key': 'song_live|artist', 'video_id': 'vid_2',
             'title': 'Song (Live)', 'artist': 'Artist', 'duration': 180, 'genre': 'Rock', 'year': 2020},
        ],
        'picks': ['vid_1', 'vid_2'],
        'banned': [],
        'artist_contexts': {},
        'version_policy': {'membership_revision': 'rev-1', 'confirmed_memberships': {}, 'destination_recordings': []},
    }

    transitions = RoadTripTransitions(inputs)
    updated = transitions.normalize(state, 1000.0)
    assert updated['version_policy']['membership_revision'] == 'rev-2'
    assert calls == {
        'inputs': 1,
        'own': 1,
        'axes': 1,
        'ranking': 1,
        'excluded': 1,
        'version_policy': 1,
        'recording_keys': 1,
    }


def test_taste_album_inputs_skips_second_album_tracks_scan_and_preserves_days(store):
    first = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('vid_rt_1', 'Album Song 1', 'Album Artist',
                              album='Saved Album', album_browse_id='MPRE_rt_2587', duration_s=180)
    store.tracks.upsert_track('vid_rt_2', 'Single Song', 'Solo Artist', duration_s=200)
    k1 = store.conn.execute(
        "SELECT r.identity_key FROM track_sources s JOIN recordings r ON r.id=s.recording_id WHERE s.video_id='vid_rt_1'"
    ).fetchone()[0]
    k2 = store.conn.execute(
        "SELECT r.identity_key FROM track_sources s JOIN recordings r ON r.id=s.recording_id WHERE s.video_id='vid_rt_2'"
    ).fetchone()[0]
    store.history.import_play_events(first, [
        (k1, 'vid_rt_1', 1704067200.0),
        (k1, 'vid_rt_1', 1704153600.0),
        (k2, 'vid_rt_2', 1704067200.0),
    ], source='live')

    queries = []
    orig_exec = store.conn.execute
    class TrackStore:
        _read_only = True

        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def memoized_read(self, _key, fn):
            return fn()

        @property
        def conn(self):
            class ProxyConn:
                def execute(_, sql, params=()):
                    queries.append(sql)
                    return orig_exec(sql, params)
            return ProxyConn()

    repo = type(store.collection.repository)(TrackStore(store))
    result = repo.taste_album_inputs()
    assert len([q for q in queries if 'album_tracks' in q]) == 1
    assert any('listening_days' in q for q in queries)
    assert result['days'] == {k1: 2}
    assert k2 not in result['days']


def test_road_trip_queries_run_inside_worker_coordinator_background_turn(store):
    first = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('vid_wt_1', 'Road Song', 'Road Artist',
                              album='Road Album', album_browse_id='MPRE_wt_2587', duration_s=180)
    k1 = store.conn.execute(
        "SELECT r.identity_key FROM track_sources s JOIN recordings r ON r.id=s.recording_id WHERE s.video_id='vid_wt_1'"
    ).fetchone()[0]
    store.history.import_play_events(first, [(k1, 'vid_wt_1', 1704067200.0)], source='live')

    coordinator = WorkerCoordinator(store)
    try:
        def background_turn():
            counts = store.rec_query.play_counts()
            songs = store.rec_query.library_songs()
            facets = store.rec_query.repository.tagged_facets()
            fvals = store.rec_query.repository.facet_values()
            album_inputs = store.collection.repository.taste_album_inputs()
            transitions = road_trip_composition.transitions(store)
            started = transitions.start(
                {'id': 1, 'name': 'Trip', 'own_pct': 100, 'artists': [], 'genres': [],
                 'target_minutes': 30, 'familiarity_pct': 50, 'blacklist_genres': []},
                1704067200.0,
                1,
            )
            return counts, songs, facets, fvals, album_inputs, started

        counts, songs, facets, fvals, album_inputs, started = coordinator.submit(
            background_turn, name='road_trip: check'
        ).result(5)
        assert counts == {k1: 1}
        assert len(songs) == 1
        assert facets == []
        assert fvals == []
        assert album_inputs['days'] == {k1: 1}
        assert started['picks']
    finally:
        coordinator.shutdown()
        assert coordinator.join(5)


def test_road_trip_initial_page_renders_existing_draft_directly(store, monkeypatch):
    from tests.conftest import FakeClient
    from tests.web.test_road_trip_routes import _app

    rid = store.road_trip.save_road_trip_recipe(None, 'Direct Route', 100, [], ['Rock'], 30, 1000.0)
    store.tracks.upsert_track('rt_def_1', 'Route Song', 'Route Artist', 'Album', 180)
    store.road_trip.save_road_trip_draft(rid, {
        'own_pct': 100,
        'familiarity_pct': 50,
        'target_minutes': 30,
        'seed': 1,
        'revision': 'rev-1',
        'building': True,
        'generation': 'orphan-gen',
        'inputs': {'artists': [], 'genres': ['Rock']},
        'targets': {'mine': {'genre:rock': 1.0}, 'theirs': {}},
        'axes': {'mine': [], 'theirs': []},
        'pool': [],
        'picked': [],
        'picks': [],
        'banned': [],
        'artist_contexts': {},
    }, 1000.0)

    c, _ = _app(store, client=FakeClient(), monkeypatch=monkeypatch)
    normalize_calls = []
    from yt_playlist.controllers.road_trip_drafts import RoadTripDrafts
    orig_view = RoadTripDrafts.view_with_measurement
    monkeypatch.setattr(
        RoadTripDrafts,
        'view_with_measurement',
        lambda self, *a, **kw: (normalize_calls.append(True), orig_view(self, *a, **kw))[1],
    )

    page = c.get('/road_trip')
    assert page.status_code == 200
    assert 'Direct Route' in page.text
    assert 'hx-get="/road_trip/body"' not in page.text
    assert 'roadTripScreen(null)' in page.text
    assert len(normalize_calls) == 1
    assert 'id="rt-draft-' in page.text


def test_draft_view_persists_normalized_state_once(store, monkeypatch):
    from tests.web.test_road_trip_routes import _app, _recipe, _stub_pools

    _stub_pools(monkeypatch, store)
    c, _ = _app(store, monkeypatch=monkeypatch)
    rid = _recipe(store, own_pct=100, artists=[], genres=[])
    assert c.post(f'/road_trip/recipes/{rid}/build').status_code == 200

    saved = store.road_trip.get_road_trip_draft(rid)
    saved['version_policy'] = {**saved['version_policy'], 'membership_revision': 'stale-rev'}
    stale_revision = saved['revision']
    store.road_trip.replace_road_trip_draft(rid, saved, 1000.0, expected_revision=stale_revision)

    from yt_playlist.composition.road_trip_composition import drafts
    from yt_playlist.core.activity import Activity

    drafts_ctrl = drafts(store, now=lambda: 1001.0, work=Activity(), spawn=lambda fn: fn())

    first = drafts_ctrl.view(rid)
    assert first is not None
    assert first['state']['revision'] != stale_revision
    assert store.road_trip.get_road_trip_draft(rid)['revision'] == first['state']['revision']

    # Second view sees an already-current draft: zero re-picks and zero revision writes.
    from yt_playlist.controllers.road_trip_transitions import RoadTripFacts
    monkeypatch.setattr(RoadTripFacts, 'own', lambda *a, **kw: (_ for _ in ()).throw(
        AssertionError('Warm normalized draft should not reload library pool')))
    second = drafts_ctrl.view(rid)
    assert second['state']['revision'] == first['state']['revision']


def test_road_trip_facts_own_uses_loaded_songs_for_artist_fallbacks(store, monkeypatch):
    from yt_playlist.controllers.road_trip_transitions import RoadTripFacts

    songs = [
        {'key': 's1|a', 'video_id': 'v1', 'title': 'T1', 'artist': 'Artist', 'album': '',
         'thumbnail': None, 'duration': 200, 'genre': 'Rock', 'year': 1995, 'liked': False},
        {'key': 's2|a', 'video_id': 'v2', 'title': 'T2', 'artist': 'Artist', 'album': '',
         'thumbnail': None, 'duration': 200, 'genre': '', 'year': None, 'liked': False},
    ]

    class SpyQuery:
        def library_songs(self):
            return songs

        def play_counts(self):
            return {}

        def artist_genre_years(self):
            raise AssertionError('Should derive fallback genres/years from library_songs()')

    class DummyModel:
        def suppressed_keys(self, surface, now):
            return set()

        def muted_artists(self):
            return set()

    facts = RoadTripFacts(SpyQuery(), DummyModel(), store.genres)
    own = facts.own({}, 1000.0)
    by_vid = {row['video_id']: row for row in own}
    assert by_vid['v2']['genre'] == 'Rock'
    assert by_vid['v2']['year'] == 1995


def test_driver_scores_allow_stale_reuses_prepared_cache_across_playback_ticks(store, monkeypatch):
    from yt_playlist.library import personal_scores

    first = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('vid_ps_1', 'Song 1', 'Artist 1', duration_s=200)
    key = store.tracks.identity_key_for_video('vid_ps_1')
    personal_scores.clear(store)
    personal_scores.prepare(store, 1000.0, include_content=True)

    # Routine playback tick bumps `player_events` revision, making strict stamp stale.
    store.player_events.record_player_event(first, 'tick', 'vid_ps_1', 10.0, 200.0, None, None, 1005.0)
    monkeypatch.setattr(personal_scores, '_compute_collaborative',
                        lambda *a, **kw: (_ for _ in ()).throw(AssertionError('Should reuse prepared collab')))
    monkeypatch.setattr(personal_scores, '_compute_content_scores',
                        lambda *a, **kw: (_ for _ in ()).throw(AssertionError('Should reuse prepared content')))

    with store.read_view(pinned=True) as reader:
        scores = personal_scores.driver_scores(reader, 1006.0, [key], allow_stale=True)
    assert isinstance(scores, dict)


def test_content_vector_pools_reads_each_embedding_pack_once(store, monkeypatch):
    import numpy as np

    vec = np.array([1.0, 0.0], dtype=np.float32).tobytes()
    vectors = []
    for idx in range(600):
        vid = f'vid_pool_{idx}'
        store.tracks.upsert_track(vid, f'Track {idx}', f'Artist {idx}', duration_s=200, library=True)
        vectors.append((store.tracks.identity_key_for_video(vid), vec))
    store.rec_model.replace_rec_content_vectors(vectors)

    read_calls = []
    orig_read_many = store.rec_model.vectors.files.read_many
    monkeypatch.setattr(
        store.rec_model.vectors.files,
        'read_many',
        lambda kind, rows: (read_calls.append((kind, len(rows))), orig_read_many(kind, rows))[1],
    )

    pools = store.rec_model.content_vector_pools([k for k, _ in vectors])
    assert len(pools['library']) == 600
    assert read_calls == [('recording', 600)]


def test_unrelated_version_revision_bump_advances_policy_without_reloading_pool():
    calls = {'own': 0, 'ranking': 0, 'recording_keys': 0, 'version_policy': 0}

    class SpyFacts:
        def version_revision(self):
            return 'rev-2'

        def version_policy(self):
            calls['version_policy'] += 1
            return {
                'confirmed_memberships': {'other|artist': ['work:99']},
                'destination_recordings': [],
                'membership_revision': 'rev-2',
            }

        def own(self, state, now):
            calls['own'] += 1
            return []

        def axes(self, state, own=()):
            return {}

        def ranking(self, state, own, now):
            calls['ranking'] += 1
            return TrackRanking()

        def excluded(self, state, now):
            return frozenset()

        def recording_keys(self, state):
            calls['recording_keys'] += 1
            return {'vid_1': 'song|artist'}

    @contextmanager
    def inputs():
        yield SpyFacts()

    state = {
        'own_pct': 100,
        'familiarity_pct': 50,
        'target_minutes': 30,
        'seed': 7,
        'inputs': {'artists': [], 'genres': []},
        'targets': {'mine': {}, 'theirs': {}},
        'axes': {'mine': [], 'theirs': []},
        'pool': [],
        'picked': [{'source': 'mine', 'key': 'song|artist', 'video_id': 'vid_1',
                    'title': 'Song', 'artist': 'Artist', 'duration': 180, 'genre': 'Rock', 'year': 2020}],
        'picks': ['vid_1'],
        'banned': [],
        'artist_contexts': {},
        'version_policy': {'membership_revision': 'rev-1', 'confirmed_memberships': {}, 'destination_recordings': []},
    }

    updated = RoadTripTransitions(inputs).normalize(state, 1000.0)
    assert updated['version_policy']['membership_revision'] == 'rev-2'
    assert calls == {'own': 0, 'ranking': 0, 'recording_keys': 1, 'version_policy': 1}


def test_driver_scores_allow_stale_reuses_non_empty_cache_across_background_churn(store, monkeypatch):
    import numpy as np
    from yt_playlist.library import personal_scores

    account = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('vid_churn_1', 'Song 1', 'Artist 1', duration_s=200, library=True)
    store.tracks.upsert_track('vid_churn_2', 'Song 2', 'Artist 2', duration_s=200, library=True)
    k1 = store.tracks.identity_key_for_video('vid_churn_1')
    k2 = store.tracks.identity_key_for_video('vid_churn_2')
    vec = np.array([1.0, 0.0], dtype=np.float32).tobytes()
    store.rec_model.replace_rec_vectors([(k1, vec), (k2, np.array([0.8, 0.6], dtype=np.float32).tobytes())])
    pid = store.playlists.upsert_playlist(account, 'pl_churn', 'Favs', 1, 'favs', 1.0)
    entries = store.tracks.track_ids_for_videos(['vid_churn_1'])
    store.playlists.set_playlist_tracks(pid, [entries['vid_churn_1']])

    personal_scores.clear(store)
    assert personal_scores.prepare(store, 1000.0, include_content=True) is True

    # Routine background writes (history plays + library track metadata additions) must not force blocking recompute.
    store.history.record_play_event(account, 'vid_churn_1', 'vid_churn_1', 1002.0, source_timezone='UTC')
    store.tracks.upsert_track('vid_churn_3', 'Song 3', 'Artist 3', duration_s=190, library=True)

    monkeypatch.setattr(personal_scores, '_compute_collaborative',
                        lambda *a, **kw: (_ for _ in ()).throw(AssertionError('Should reuse prepared collab')))
    monkeypatch.setattr(personal_scores, '_compute_content_scores',
                        lambda *a, **kw: (_ for _ in ()).throw(AssertionError('Should reuse prepared content')))

    with store.read_view(pinned=True) as reader:
        scores = personal_scores.driver_scores(reader, 1006.0, [k1, k2], allow_stale=True)
    assert scores


def test_warm_normalize_does_not_shrink_genre_families_or_rewrite_draft(store, monkeypatch):
    from tests.web.test_road_trip_routes import _app, _recipe, _stub_pools

    _stub_pools(monkeypatch, store)
    c, _ = _app(store, monkeypatch=monkeypatch)
    rid = _recipe(store, own_pct=100, artists=[], genres=[])
    assert c.post(f'/road_trip/recipes/{rid}/build').status_code == 200

    first_saved = store.road_trip.get_road_trip_draft(rid)
    assert first_saved is not None
    # Simulate a full-library genre_families entry built from unpicked genres too.
    first_saved['genre_families'] = {**(first_saved.get('genre_families') or {}), 'Jazz': 'Jazz'}
    store.road_trip.replace_road_trip_draft(
        rid, first_saved, 1000.0, expected_revision=first_saved['revision'],
    )
    seeded = store.road_trip.get_road_trip_draft(rid)

    from yt_playlist.composition.road_trip_composition import drafts
    from yt_playlist.core.activity import Activity

    drafts_ctrl = drafts(store, now=lambda: 1001.0, work=Activity(), spawn=lambda fn: fn())
    first_view = drafts_ctrl.view(rid)
    assert first_view['state']['revision'] == seeded['revision']
    assert first_view['state']['genre_families']['Jazz'] == 'Jazz'
    second_view = drafts_ctrl.view(rid)
    assert second_view['state']['revision'] == seeded['revision']
