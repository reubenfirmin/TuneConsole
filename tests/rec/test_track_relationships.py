"""Relationships answer seeded queries. Only listener evidence establishes affinity."""
import logging
from types import SimpleNamespace

import numpy as np
import pytest

from tests.rec.test_permanent_taste import DAY, _complete
from yt_playlist.core import personal_score_cache
from yt_playlist.library import personal_scores
from yt_playlist.rec import cluster_ranking, embed, embedding_training, recording_ranking
from yt_playlist.rec.embedding_vectors import VectorSpace
from yt_playlist.rec.rec_worker import RecWorker


def test_seed_groups_and_bridge_use_the_selected_tracks():
    keys = ['east', 'north', 'west', 'between', 'other']
    matrix = np.array([[1., 0.], [0., 1.], [-1., 0.], [.8, .6], [-.6, .8]])
    space = VectorSpace(keys, matrix, {key: i for i, key in enumerate(keys)})
    empty = VectorSpace([], None, {})
    assert embed.neighbors(None, 'east', topn=1, _space=space) == [('between', .8)]
    pair = ['east', 'north']
    assert cluster_ranking.expand_spaces(space, empty, pair, w=0.)[0][0] == 'between'
    # The pair is one branch and gets equal say with the other branch.
    branches = cluster_ranking.expand_spaces(space, empty, [*pair, 'west'], w=0.,
        seed_groups=[pair, ['west']], fanout=0.)
    assert branches[0][0] == 'other'
    link = embed.geometry(space, 'north', ['east'])
    assert link == {'score': 0., 'bridge': 'between'}
    link = embed.geometry(space, 'between', pair)
    assert link['score'] == pytest.approx(1.4 / np.sqrt(2))


def test_refitting_neighbors_cannot_supply_personal_approval(file_backed_store):
    store = file_backed_store
    owner = store.accounts.upsert_account('main', None, True)
    guest = store.accounts.upsert_account('other', None, False)
    ids = [store.tracks.upsert_track(f'seed{i}', f'Song {i}', f'Artist {i}') for i in range(4)]
    keys = [store.tracks.identity_key_for_video(f'seed{i}') for i in range(4)]
    playlist = store.playlists.upsert_playlist(owner, 'list', 'List', 4, 'h', 1)
    store.playlists.set_playlist_tracks(playlist, ids)
    store.tracks.record_item_ratings(guest, {'seed1': 'LIKE'}, source='api', now=100)

    def scores():
        personal_scores.prepare(store, 1000)
        recording_ranking.run_batch(store, 1000)
        rows = store.recommendations.page('home', 'all', 'wheelhouse')
        return {row['key']: row['score'] for row in rows}

    def publish(rows):
        store.rec_model.replace_rec_vectors([
            (key, np.asarray(row, np.float32).tobytes()) for key, row in zip(keys, rows, strict=True)])
        return embed.track_neighbors(store, keys[0], topn=1)[0][0]

    _complete(store, 1000)
    assert publish([[1, 0], [1, 0], [0, 1], [-1, 0]]) == keys[1]
    assert scores() == dict.fromkeys(keys)
    store.tracks.record_item_ratings(owner, {'seed0': 'LIKE'}, source='api', now=200)
    _complete(store, 1000)
    before = scores()
    assert before[keys[0]] > 0
    assert all(before[key] is None for key in keys[1:])
    store.playlists.set_playlist_tracks(playlist, ids[:3])
    assert publish([[1, 0], [0, 1], [1, 0], [-1, 0]]) == keys[2]
    # A preview may refresh between worker batches. It cannot empty the
    # existing personal ranks or claim that the ranking worker ran.
    personal_scores.collaborative(store, 1000)
    preview = personal_score_cache.get(store)
    assert not preview.worker_prepared
    assert preview.recording_scores == {keys[0]: before[keys[0]]}
    assert personal_scores.prepare(store, 1000, include_content=False)
    assert scores() == before
    assert set(personal_score_cache.get(store).recording_scores) == {keys[0]}


def test_listening_day_alone_can_fit_vectors_without_earning_affinity(file_backed_store):
    store = file_backed_store
    owner = store.accounts.upsert_account('main', None, True)
    keys = []
    for i in range(8):
        video = f'song{i}'
        store.tracks.upsert_track(video, f'Song {i}', f'Artist {i}')
        key = store.tracks.identity_key_for_video(video)
        keys.append(key)
        at = (50 + i // 2) * DAY + 43200 + i * 180
        store.history.record_play_event(owner, key, video, at, source_timezone='UTC')
    groups = store.rec_evidence.relationship_baskets()
    assert len(groups.listening_days) == 4
    fitted = embedding_training.build_vectors_from_baskets(groups.listening_days, dim=2)
    assert set(fitted.keys) == set(keys)
    assert np.linalg.norm(fitted.matrix) > 0
    _complete(store, 55 * DAY)
    personal_scores.prepare(store, 55 * DAY)
    ranking = personal_score_cache.get(store).ranking
    traces = ranking.traces(store, keys)
    assert len(traces) == len(keys)
    # These imported starts have no measured completion or exit.
    assert all(row['durable'] == 0 and row['plays'] == 0 for row in traces.values())
    assert any(row['transient_delta'] > 0 for row in traces.values())


def test_affinity_publication_refreshes_scores_without_vectors(file_backed_store):
    store = file_backed_store
    owner = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('solo', 'Solo', 'Singer')
    key = store.tracks.identity_key_for_video('solo')
    for at, status, sign in [(100, 'LIKE', 1), (200, 'DISLIKE', -1), (300, 'INDIFFERENT', 0)]:
        store.tracks.record_item_ratings(owner, {'solo': status}, source='api', now=at)
        personal_scores.prepare(store, 1000)
        _complete(store, 1000)
        assert personal_scores.prepare(store, 1000)
        scores = personal_score_cache.get(store).recording_scores
        assert np.sign(scores.get(key, 0.)) == sign


def test_late_listener_publication_revisits_idle_rankings(file_backed_store):
    store = file_backed_store
    owner = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('solo', 'Solo', 'Singer')
    store.tracks.record_item_ratings(owner, {'solo': 'LIKE'}, source='api', now=100)
    content = store.prepared_content
    content.publish_capture(content.capture(content.pending()), 1000)
    worker = RecWorker(SimpleNamespace(store=store, now_fn=lambda: 1000, logger=logging.getLogger('test')))

    def wheelhouse():
        return store.recommendations.page('home', 'all', 'wheelhouse')[0]['score']

    def finish_sweep():
        for _ in range(10):
            if worker._rank_recordings().after == 300:
                return
        raise AssertionError('Ranking worker did not go idle')

    worker._prepare_personal_scores()
    finish_sweep()
    assert wheelhouse() is None
    _complete(store, 1000)
    # A ranking turn can consume the database revisions before score preparation.
    finish_sweep()
    worker._prepare_personal_scores()
    worker._rank_recordings()
    assert wheelhouse() > 0
