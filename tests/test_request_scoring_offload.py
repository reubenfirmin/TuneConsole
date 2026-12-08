"""Focused parity, freshness, and offload checks for #2011, #2012, and #2014."""
import json
import re
import time

import numpy as np
import pytest

from tests import model_support
from tests.conftest import FakeClient, seed_catalog_track
from tests.derived_rating_support import seed_like
from tests.recommendation_support import seed_publication_subjects
from tests.retained_rating_support import apply_model_ratings
from tests.road_trip_support import _recipe, complete_draft
from tests.taste_support import _client
from tests.test_eclecticism import publish_profiles
from yt_playlist.library import eclecticism, personal_scores
from yt_playlist.composition import road_trip_composition
from yt_playlist.rec import embedding_vectors as vectors, rec_params, road_trip_candidates as candidates, scoring, summary_inputs, surfaces
from tests import road_trip_support as road_trip


def _seed_taste_corpus(store, count=80):
    iid = store.accounts.upsert_account('main', None, True)
    genres = ('Techno', 'Folk', 'Jazz', 'Ambient', '')
    artists = ('Alpha', 'Beta', 'Gamma', 'Delta', 'Epsilon', 'Zeta')
    inputs = []
    for i in range(count):
        artist = artists[i % len(artists)]
        genre = genres[i % len(genres)]
        year = 1990 + (i % 4) * 10 if i % 5 != 0 else None
        inputs.append(dict(
            key=f'song{i}|{artist.lower()}',
            video_id=f'v{i:04d}',
            title=f'Song {i}',
            artist=artist,
            album=f'Album {i % 6}',
            genre=genre,
            year=year,
            thumbnail=f'/static/cover-{i % 4}.jpg',
        ))
    seed_publication_subjects(store, inputs)
    entries = store.tracks.track_ids_for_videos(row['video_id'] for row in inputs)
    p1 = store.playlists.upsert_playlist(iid, 'P1', 'Night drive', 20, 'p1', 1.0)
    p2 = store.playlists.upsert_playlist(iid, 'P2', 'Sunday', 20, 'p2', 1.0)
    store.playlists.set_playlist_tracks(p1, [entries[f'v{i:04d}'] for i in range(0, 40, 2)])
    store.playlists.set_playlist_tracks(p2, [entries[f'v{i:04d}'] for i in range(1, 40, 2)])
    now = 100 * 86400.0
    store.history.record_history_plays(iid, now - 3600, [f'song{i}|alpha' for i in range(0, 24, 6)], source_timezone='UTC')
    store.history.record_history_plays(iid, now - 300, [f'song{i}|beta' for i in range(1, 24, 6)], source_timezone='UTC')
    # Seed non-neutral permanent weights + recent feedback so axis centering and traces are exercised.
    store.rec_model.set_weight('genre:techno', 1.35, now=now - 10)
    store.rec_model.set_weight('era:1990s', 0.85, now=now - 10)
    store.rec_model.record_feedback('for_you', 'song6|alpha', 'more', now=now - 600)
    apply_model_ratings(store, {'song2|gamma': 'DISLIKE'}, now=now - 500)
    model_support.build_track_model(store, dim=8)
    # Give half the corpus audio features so audio presence is mixed.
    with store.conn:
        store.conn.execute(
            "UPDATE track_sources SET loudness=-8.5, effective_loudness=-8.5 "
            "WHERE video_id IN (" + ",".join(f"'v{i:04d}'" for i in range(0, count, 2)) + ")"
        )
    return iid, now, inputs


def _assert_trace_equal(actual, expected):
    for field in ('durable', 'transient_delta', 'session_delta', 'now_delta', 'audio_delta',
                  'combined', 'rank_base', 'breadth', 'axis_product', 'axis_applied', 'axis_cap', 'final'):
        assert actual[field] == pytest.approx(expected[field]), f'mismatch on {field}'
    assert actual['axes'] == pytest.approx(expected['axes'])
    assert actual['axis_labels'] == expected['axis_labels']
    assert actual['metadata_present'] == expected['metadata_present']


def test_2011_taste_sample_and_comparison_reuse_prepared_scores_and_trace_only_displayed_keys(
        file_backed_store, monkeypatch):
    store = file_backed_store
    _, now, _ = _seed_taste_corpus(store, count=80)

    # Exact reference from full-population score_with_traces.
    pt = scoring.playlist_taste(store, now=now)
    model_keys, V, idx = vectors.load_vectors(store)
    ref_scores, ref_traces = scoring.score_with_traces(store, pt, model_keys, V, idx, now)

    # Background worker prepares shared personal scores once.
    assert personal_scores.prepare(store, now) is True

    load_calls = []
    comp_calls = []
    full_trace_calls = []
    subset_trace_sizes = []

    orig_load = vectors.load_vectors
    orig_comp = scoring.personalized_track_components
    orig_full = scoring.score_with_traces
    orig_subset = scoring.axis_details_for_subset

    monkeypatch.setattr(vectors, 'load_vectors', lambda *a, **kw: (load_calls.append(1), orig_load(*a, **kw))[1])
    monkeypatch.setattr(scoring, 'personalized_track_components',
                        lambda *a, **kw: (comp_calls.append(1), orig_comp(*a, **kw))[1])
    monkeypatch.setattr(scoring, 'score_with_traces',
                        lambda *a, **kw: (full_trace_calls.append(1), orig_full(*a, **kw))[1])
    monkeypatch.setattr(scoring, 'axis_details_for_subset',
                        lambda st, keys, *a, **kw: (subset_trace_sizes.append(len(keys)),
                                                    orig_subset(st, keys, *a, **kw))[1])

    sample = surfaces.taste_sample(store, now, limit=8)
    assert len(sample) == 8
    assert load_calls == []
    assert comp_calls == []
    assert full_trace_calls == []
    assert subset_trace_sizes == [8]
    for item in sample:
        assert item.score == pytest.approx(ref_scores[item.key])
        assert item.trace is not None
        _assert_trace_equal(item.trace, ref_traces[item.key])
        assert isinstance(item.trace['contexts'], list)

    baseline_keys = [model_keys[0], model_keys[5], model_keys[10]]
    comparison = surfaces.taste_comparison(store, now, keys=baseline_keys, limit=24)
    assert comparison
    assert load_calls == []
    assert comp_calls == []
    assert full_trace_calls == []
    assert len(subset_trace_sizes) == 2
    assert subset_trace_sizes[-1] <= 24 + len(baseline_keys)
    assert subset_trace_sizes[-1] < len(model_keys)
    for row in comparison:
        assert row['score'] == pytest.approx(ref_scores[row['key']])
        _assert_trace_equal(row['trace'], ref_traces[row['key']])


def test_2011_control_change_invalidates_prepared_scores_without_serving_stale_values(
        file_backed_store, monkeypatch):
    store = file_backed_store
    _, now, _ = _seed_taste_corpus(store, count=60)
    assert personal_scores.prepare(store, now) is True
    before = surfaces.taste_comparison(store, now, limit=12)
    baseline_keys = [row['key'] for row in before]

    # Change a control parameter: must invalidate prepared scores immediately.
    rec_params.set_param(store, 'axis_weight_cap', 2.0)

    load_calls = []
    orig_load = vectors.load_vectors
    monkeypatch.setattr(vectors, 'load_vectors', lambda *a, **kw: (load_calls.append(1), orig_load(*a, **kw))[1])

    after = surfaces.taste_comparison(store, now, keys=baseline_keys, limit=12)
    # Single scoring pass on cache miss (never twice like before!).
    assert len(load_calls) == 1

    # Verify fresh scores match exact full-population scoring under the new cap.
    pt = scoring.playlist_taste(store, now=now)
    model_keys, V, idx = orig_load(store)
    ref_scores, ref_traces = scoring.score_with_traces(store, pt, model_keys, V, idx, now)
    for row in after:
        assert row['score'] == pytest.approx(ref_scores[row['key']])
        _assert_trace_equal(row['trace'], ref_traces[row['key']])
    assert any(row['trace']['axis_cap'] == pytest.approx(2.0) for row in after)

    # Subsequent sample / comparison hits the refreshed prepared scores without reloading vectors.
    load_calls.clear()
    surfaces.taste_sample(store, now, limit=8)
    surfaces.taste_comparison(store, now, keys=baseline_keys, limit=12)
    assert load_calls == []

    # Unrelated report/draft file publications (e.g. eclecticism.prepare) must not invalidate prepared scores.
    eclecticism.prepare(store, now)
    surfaces.taste_sample(store, now, limit=8)
    assert load_calls == []


def test_2012_eclecticism_prepares_in_background_and_profile_reads_prepared_report(
        file_backed_store, monkeypatch):
    store = file_backed_store
    now = 100 * 86400.0
    keys = ['soft|artist', 'forceful|artist']
    for title, genre in (('soft', 'Techno'), ('forceful', 'Jazz')):
        key = f'{title}|artist'
        seed_catalog_track(store, key, title.title(), 'Artist', video_id=title, genre=genre, duration_s=120)
        seed_like(store, key, 10)
    publish_profiles(store, {
        'soft|artist': {'intensity': 0.0, 'instrumental': 1.0, 'mood_acoustic': 1.0},
        'forceful|artist': {'intensity': 1.0, 'instrumental': 0.0, 'mood_acoustic': 0.0},
    })

    expected = eclecticism.read(store, now)
    assert expected['score'] is not None

    with _client(store, now=now) as client:
        report = eclecticism.prepare(store, now)
        assert report is not None
        assert store.rec_proposals.has_proposals('eclecticism') is True

        # Profile read and eclecticism.view must NOT invoke _read once prepared.
        def fail_read(*args, **kwargs):
            raise AssertionError('Taste profile recalculated eclecticism synchronously')

        monkeypatch.setattr(eclecticism, '_read', fail_read)
        assert eclecticism.view(store, now) == expected

        response = client.get('/taste/panels/profile')
        assert response.status_code == 200
        embedded = json.loads(re.search(r'data-eclecticism>(.*?)</script>', response.text, re.S)[1])
        assert embedded == expected


def test_2012_background_enabled_never_calculates_synchronously_and_refreshes_on_new_evidence(
        file_backed_store, monkeypatch):
    store = file_backed_store
    now = 100 * 86400.0
    for title, genre in (('soft', 'Techno'), ('mid', 'Rock'), ('forceful', 'Jazz')):
        key = f'{title}|artist'
        seed_catalog_track(store, key, title.title(), 'Artist', video_id=title, genre=genre, duration_s=120)
    publish_profiles(store, {
        'soft|artist': {'intensity': 0.0},
        'mid|artist': {'intensity': 0.5},
        'forceful|artist': {'intensity': 1.0},
    })
    seed_like(store, 'soft|artist', 10)
    seed_like(store, 'mid|artist', 20)

    # Before first preparation, background_enabled=True never blocks the request.
    stale_requests = []
    orig_read = eclecticism._read
    monkeypatch.setattr(eclecticism, '_read', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('sync calc')))
    initial = eclecticism.view(store, now, background_enabled=True, on_stale=lambda: stale_requests.append('stale'))
    assert initial['score'] is None
    assert len(stale_requests) == 1

    # Run background preparation.
    monkeypatch.setattr(eclecticism, '_read', orig_read)
    fp_before = summary_inputs.inputs(store, 'eclecticism', now)
    assert eclecticism.prepare(store, now) is not None
    fp_prepared = summary_inputs.inputs(store, 'eclecticism', now)
    assert fp_prepared[-1] is True

    monkeypatch.setattr(eclecticism, '_read', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('sync calc')))
    stale_requests.clear()
    served = eclecticism.view(store, now, background_enabled=True, on_stale=lambda: stale_requests.append('stale'))
    assert served['score'] is not None
    assert stale_requests == []

    # Add a new like -> invalidates summary_inputs fingerprint; profile still serves last-good & queues refresh.
    seed_like(store, 'forceful|artist', 30)
    fp_after_like = summary_inputs.inputs(store, 'eclecticism', now)
    assert fp_after_like[:-1] != fp_prepared[:-1]
    stale_view = eclecticism.view(store, now, background_enabled=True, on_stale=lambda: stale_requests.append('stale'))
    assert stale_view == served
    assert stale_requests == ['stale']

    # Re-run background preparation -> updated score includes the new like.
    monkeypatch.setattr(eclecticism, '_read', orig_read)
    assert eclecticism.prepare(store, now) is not None
    updated = eclecticism.view(store, now, background_enabled=True)
    assert updated['likes'] == 3
    assert updated['score'] > served['score']

    # Clearing learned outputs clears the prepared eclecticism report too.
    store.rec_proposals.discard_learned_outputs()
    assert store.rec_proposals.has_proposals('eclecticism') is False


def test_2014_road_trip_transitions_reuse_prepared_scores_and_match_full_scorer(
        file_backed_store, monkeypatch):
    store = file_backed_store
    iid = store.accounts.upsert_account('main', None, True)
    now = 100 * 86400.0

    # Create 16 library tracks (12 collaborative + 4 content-only) plus 30 unrelated corpus tracks.
    own_rows = []
    collab_vecs = []
    content_vecs = []
    for i in range(16):
        genre = 'Rock' if i % 2 == 0 else 'Jazz'
        year = 1995 if i % 2 == 0 else 2005
        vid = f'own{i}'
        title = f'Own {i}'
        artist = f'OwnArtist {i % 4}'
        seed_catalog_track(store, f'{title.lower()}|{artist.lower()}', title, artist,
                           video_id=vid, genre=genre, mb_year=str(year), duration_s=300)
        key = store.tracks.identity_key_for_video(vid)
        row = candidates._candidate(vid, title, artist, '', None, 300, 'mine', genre, year)
        row.update(key=key, fam=0.5, score=1.0)
        own_rows.append(row)
        vec = np.array([1.0 if i % 2 == 0 else 0.2, 0.2 if i % 2 == 0 else 1.0, 0.1 * (i % 5), 0.3], dtype=np.float32)
        vec /= np.linalg.norm(vec)
        if i < 12:
            collab_vecs.append((key, vec.tobytes()))
        content_vecs.append((key, vec.tobytes()))

    # Unrelated corpus tracks that Road Trip does not need content vectors for.
    for i in range(30):
        vid = f'extra{i}'
        seed_catalog_track(store, f'extra {i}|other', f'Extra {i}', 'Other', video_id=vid, genre='Techno', duration_s=240)
        key = store.tracks.identity_key_for_video(vid)
        vec = np.array([0.0, 0.0, 1.0, 0.0], dtype=np.float32)
        collab_vecs.append((key, vec.tobytes()))
        content_vecs.append((key, vec.tobytes()))

    # Passenger track vector.
    seed_catalog_track(store, 'guest|guest artist', 'Guest', 'Guest Artist',
                       video_id='guest0', genre='Rock', mb_year='1998', duration_s=300)
    guest_key = store.tracks.identity_key_for_video('guest0')
    content_vecs.append((guest_key, np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32).tobytes()))

    # Playlist taste + weight.
    entries = store.tracks.track_ids_for_videos([f'own{i}' for i in range(8)])
    pid = store.playlists.upsert_playlist(iid, 'P1', 'Driving', 8, 'h', 1.0)
    store.playlists.set_playlist_tracks(pid, [entries[f'own{i}'] for i in range(0, 8, 2)])
    store.rec_model.set_weight('genre:rock', 1.3, now=now - 10)
    store.rec_model.replace_rec_vectors(collab_vecs)
    store.rec_model.replace_rec_content_vectors(content_vecs)

    passengers = [candidates._candidate('guest0', 'Guest', 'Guest Artist', '', None, 300, 'theirs', 'Rock', 1998)]
    passengers[0].update(fam=0.5, score=1.0)

    # Exact reference ranking before worker preparation.
    personal_scores.clear(store)
    with store.read_view() as reader:
        ref_ranking = road_trip_composition._rank(reader, own_rows, passengers, ['Guest Artist'], ['Rock'], now)

    # Clear on-demand cache, then verify worker prepares personal scores once.
    personal_scores.clear(store)
    assert personal_scores.prepare(store, now) is True

    load_v_calls = []
    content_space_calls = []
    comp_calls = []
    axis_calls = []
    content_pool_sizes = []

    orig_pools = store.rec_model.content_vector_pools
    monkeypatch.setattr(vectors, 'load_vectors', lambda *a, **kw: load_v_calls.append(1))
    monkeypatch.setattr(vectors, 'content_space', lambda *a, **kw: content_space_calls.append(1))
    monkeypatch.setattr(scoring, 'personalized_track_components', lambda *a, **kw: comp_calls.append(1))
    monkeypatch.setattr(scoring, '_apply_axis_weights', lambda *a, **kw: axis_calls.append(1))
    monkeypatch.setattr(type(store.rec_model), 'content_vector_pools',
                        lambda self, keys: (content_pool_sizes.append(len(set(keys))),
                                            orig_pools(keys))[1])

    # Build draft and exercise shuffle (repick), reroll, tilt, and unpin.
    monkeypatch.setattr('yt_playlist.controllers.road_trip_transitions.RoadTripFacts.own',
                        lambda self, state, at: own_rows)
    transitions = road_trip_composition.transitions(store)
    recipe = _recipe(own_pct=80, target_minutes=30, artists=['Guest Artist'], genres=['Rock'])
    state = transitions.start(recipe, now, 7)
    state['pool'] = list(passengers)
    state = transitions.finish(state, now)

    with store.read_view() as reader:
        prepared_ranking = road_trip_composition._rank(reader, own_rows, passengers, ['Guest Artist'], ['Rock'], now)
    assert prepared_ranking.driver_fit == pytest.approx(ref_ranking.driver_fit)
    assert prepared_ranking.passenger_fit == pytest.approx(ref_ranking.passenger_fit)

    state = transitions.repick({**state, 'seed': 8}, now)
    state = transitions.reroll(state, 0, now)
    state = transitions.tilt(state, 'mine', 'genre:Rock', 60, now)
    state = transitions.unpin(state, 'mine', 'genre:Rock', now)

    assert load_v_calls == []
    assert content_space_calls == []
    assert comp_calls == []
    assert axis_calls == []
    # Content vector lookup was bounded to own + passenger candidates (<= 17), never the 47-track corpus!
    assert content_pool_sizes and all(size <= len(own_rows) + len(passengers) for size in content_pool_sizes)
    assert state['picks']


@pytest.mark.parametrize('store_fixture', ['store', 'file_backed_store'])
def test_2011_and_2014_personal_scores_succeed_under_background_worker_coordinator(request, store_fixture):
    from yt_playlist.core.worker_coordinator import BACKGROUND, WorkerCoordinator

    active_store = request.getfixturevalue(store_fixture)
    _, now, inputs = _seed_taste_corpus(active_store, count=40)
    candidate_keys = [row['key'] for row in inputs[:10]]
    coordinator = WorkerCoordinator(writer=active_store)
    try:
        personal_scores.clear(active_store)
        prepared = coordinator.submit(
            lambda: personal_scores.prepare(active_store, now, include_content=True),
            name='prepare personal scores',
            priority=BACKGROUND,
        ).result(timeout=30)
        assert prepared is True

        def background_driver_scores():
            stamp = personal_scores.capture_stamp(active_store)
            with active_store.read_view(pinned=True) as reader:
                result = personal_scores.driver_scores(reader, now, candidate_keys, stamp=stamp)
                # Confirm reader stays open and usable after driver_scores.
                assert reader.rec_model.rec_vectors_count() > 0
                return result

        scores = coordinator.submit(
            background_driver_scores,
            name='road trip background driver scores',
            priority=BACKGROUND,
        ).result(timeout=30)
        assert scores

        # Also verify un-stamped driver_scores inside a pinned read_view and cold cache succeed without closing reader.
        personal_scores.clear(active_store)

        def background_unstamped_cold_driver_scores():
            with active_store.read_view(pinned=True) as reader:
                result = personal_scores.driver_scores(reader, now, candidate_keys)
                assert reader.rec_model.rec_vectors_count() > 0
                return result

        cold_scores = coordinator.submit(
            background_unstamped_cold_driver_scores,
            name='road trip background cold driver scores',
            priority=BACKGROUND,
        ).result(timeout=30)
        assert cold_scores == pytest.approx(scores)

        collab = coordinator.submit(
            lambda: personal_scores.collaborative(active_store, now),
            name='background collaborative lookup',
            priority=BACKGROUND,
        ).result(timeout=30)
        assert collab is not None
    finally:
        coordinator.shutdown()
        assert coordinator.join(timeout=10)


def test_2012_eclecticism_only_dispatch_does_not_mark_model_active():
    import logging
    import threading
    from types import SimpleNamespace
    from yt_playlist.rec.worker_dispatch import PendingDispatch
    from yt_playlist.rec.worker_queue import Job, PendingJobs

    jobs = PendingJobs()
    jobs.merge(Job.ECLECTICISM)
    assert jobs.visible is False

    active_states = []
    projected = []
    commands = SimpleNamespace(
        observations_pending=lambda: False,
        projection=lambda name: projected.append(name),
    )
    dispatch = PendingDispatch(
        jobs, commands,
        stop=threading.Event(),
        lock=threading.Lock(),
        checkpoint=lambda: None,
        schedule=lambda **kwargs: None,
        active=active_states.append,
        running=lambda value: None,
        clock=lambda: 100.0,
        logger=logging.getLogger(__name__),
    )
    list(dispatch.steps())
    assert projected == ['eclecticism']
    assert True not in active_states

    # Sanity check: a visible model job still marks active(True).
    jobs.merge(Job.FULL)
    assert jobs.visible is True
    active_states.clear()
    commands_full = SimpleNamespace(
        observations_pending=lambda: False,
        full_due=lambda: False,
        rebuild=lambda: None,
    )
    dispatch_full = PendingDispatch(
        jobs, commands_full,
        stop=threading.Event(),
        lock=threading.Lock(),
        checkpoint=lambda: None,
        schedule=lambda **kwargs: None,
        active=active_states.append,
        running=lambda value: None,
        clock=lambda: 100.0,
        logger=logging.getLogger(__name__),
    )
    list(dispatch_full.steps())
    assert True in active_states
