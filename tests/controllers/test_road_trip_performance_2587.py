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
                'confirmed_memberships': {'song|artist': ['work:1']},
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
        'picked': [{'source': 'mine', 'key': 'song|artist', 'video_id': 'vid_1',
                    'title': 'Song', 'artist': 'Artist', 'duration': 180, 'genre': 'Rock', 'year': 2020}],
        'picks': ['vid_1'],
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
