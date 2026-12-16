"""Real numerical and ranked-output parity, with one owned generation journey."""
from contextlib import closing
from copy import deepcopy

import numpy as np
import pytest

from tests import model_support
from tests.group_support import publish_keyed
from tests.genre_catalog_support import bound_catalog
from tests.recommendation_support import seed_publication_subjects
from tests.store_fixture_support import bounded_consumer_schema, initialize_consumer
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.composition import pool_composition
from yt_playlist.composition.store import Store
from yt_playlist.composition import model_composition
from yt_playlist.rec import recording_ranking, rec_params, mode_rules


GENRES = (('techno', 'Techno'), ('jazz', 'Jazz'), ('rock', 'Rock'))
SPACES = ('rec_vectors', 'rec_content_vectors', 'rec_artist_vectors', 'rec_artist_content_vectors')


def seed_completed_catalog(store):
    items = [{'key': f'song {i:03}|artist {i}', 'video_id': f'v{i}',
              'title': f'Song {i:03}', 'artist': f'Artist {i}', 'album': 'Album',
              'genre': GENRES[i * 3 // 80][1]} for i in range(80)]
    seed_publication_subjects(store, items)
    with atomic_write(store):
        # These completed native inputs sit below the numerical-model owner.
        # Provider reconciliation and artist inference have their own owners.
        store.conn.executemany('INSERT INTO artists(id,name,provisional) VALUES (?,?,1)',
                               [(i + 1, item['artist']) for i, item in enumerate(items)])
        store.conn.executemany("INSERT INTO artist_aliases VALUES (?,?,'fixture')",
                               [(i + 1, item['artist'].lower()) for i, item in enumerate(items)])
        store.conn.executemany("INSERT INTO entry_artists VALUES (?,0,?,?,'fixture')",
                               [(i + 1, i + 1, item['artist']) for i, item in enumerate(items)])
        store.conn.executemany('UPDATE recordings SET bpm=?,danceability=? WHERE id=?',
                               [(80 + i, (i % 10) / 10, i + 1) for i in range(80)])
        from yt_playlist.repos import catalog_metadata
        catalog_metadata.refresh_recordings(store.conn, range(1, 81))
        account = store.accounts.upsert_account('Listener', None, True)
        tids = [i + 1 for i in range(80)]
        for i in range(8):
            playlist = store.playlists.upsert_playlist(account, f'p{i}', f'Playlist {i}', 20, '', 1)
            store.playlists.set_playlist_tracks(playlist, (tids + tids)[i * 10:i * 10 + 20])
        store.settings.set_setting('rec_dim', '16')
    store.history.import_play_events(account, [(items[i]['key'], f'v{i}', 1000 + i) for i in range(8)])
    return tids


@pytest.fixture(scope='module', autouse=True)
def isolated_app_home(tmp_path_factory):
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv('YT_PLAYLIST_HOME', str(tmp_path_factory.mktemp('model-parity-home')))
        patch.setenv('YT_PLAYLIST_AUDIO_VIBES', '0')
        patch.setenv('YT_PLAYLIST_AUDIO_VIBE_MODEL', '')
        patch.delenv('DEEPSEEK_API_KEY', raising=False)
        bound_catalog(patch, entries=GENRES)
        yield


@pytest.fixture(scope='module')
def parity_schema(isolated_app_home):
    with bounded_consumer_schema(GENRES) as schema:
        yield schema


def test_consumer_schema_keeps_real_revision_guards_and_foreign_keys(parity_schema):
    assert parity_schema.execute('PRAGMA foreign_keys').fetchone()[0] == 1
    assert parity_schema.execute('PRAGMA query_only').fetchone()[0] == 1
    assert parity_schema._revision_script


@pytest.fixture(scope='module', params=['svd', 'item2vec'])
def parity(request, tmp_path_factory, parity_schema):
    store = Store(tmp_path_factory.mktemp('model-parity') / 'models.db')
    with closing(store.conn):
        initialize_consumer(store, parity_schema)
        # Numerical equality and committed generation visibility are the
        # subjects here; this fixture does not simulate power loss.
        store.conn.execute('PRAGMA synchronous=OFF')
        store.conn.execute('PRAGMA wal_autocheckpoint=0')
        tids = seed_completed_catalog(store)
        store.settings.set_setting('rec_embed_method', request.param)
        yield {'store': store, 'method': request.param, 'tids': tids}


def test_catalog_keeps_eighty_tracks_three_genres_and_eight_overlapping_baskets(parity):
    store = parity['store']
    assert len(parity['tids']) == len(store.rec_query.library_keys()) == 80
    assert store.rec_query.track_audio_features() == {
        f'song {i:03}|artist {i}': {'bpm': 80 + i, 'danceability': (i % 10) / 10} for i in range(80)}
    assert {genre for genre, _ in store.rec_query.track_content().values()} == {'Techno', 'Jazz', 'Rock'}
    assert store.conn.execute('SELECT count(*) FROM playlists').fetchone()[0] == 8
    assert [row[0] for row in store.conn.execute(
        'SELECT count(*) FROM playlist_items GROUP BY playlist_id ORDER BY playlist_id')] == [20] * 8
    references = store.artists.track_keys(library=True)
    assert len(references) == len(set().union(*references.values())) == 80
    assert len(store.rec_query.play_counts()) == 8
    assert not store.recommendations.available('home')
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()


@pytest.fixture(scope='module')
def established_tracks(parity):
    assert model_support.build_track_model(parity['store']) == 80
    return parity


def test_established_track_fit_has_real_sixteen_dimensional_vectors(established_tracks):
    rows = established_tracks['store'].rec_model.get_rec_vectors()
    assert len(rows) == 80
    assert all(np.frombuffer(blob, np.float32).shape == (16,) for _, blob in rows)


@pytest.fixture(scope='module')
def established_content(established_tracks):
    assert model_support.build_content_model(established_tracks['store']) == 80
    return established_tracks


def test_established_content_fit_is_coherent_and_covers_the_whole_library(established_content):
    generation = established_content['store'].rec_model.content_generation()
    assert generation['coherent'] and generation['generation']
    assert len(generation['library']) == 80


@pytest.fixture(scope='module')
def established_artists(established_content):
    assert model_support.build_collaborative_artist_model(established_content['store']) == 80
    return established_content


def test_established_artist_fit_keeps_all_distinct_artists(established_artists):
    assert len(established_artists['store'].rec_model.get_rec_artist_vectors()) == 80


@pytest.fixture(scope='module')
def established_artist_content(established_artists):
    assert model_support.build_artist_content_model(established_artists['store']) == 80
    return established_artists


def test_established_artist_content_has_real_vectors_for_each_artist(established_artist_content):
    assert len(established_artist_content['store'].rec_model.get_rec_artist_content_vectors()) == 80


@pytest.fixture(scope='module')
def established_modes(established_artist_content):
    store = established_artist_content['store']
    publish_keyed(store, [(genre, [f'song {i:03}|artist {i}' for i in range(80) if i * 3 // 80 == index],
                          index * .4) for index, (_, genre) in enumerate(GENRES)])
    established_artist_content['expected'] = {
        space: dict(getattr(store.rec_model, 'get_' + space)()) for space in SPACES}
    return established_artist_content


def test_established_groups_retain_the_real_eighty_subject_admission(established_modes):
    from yt_playlist.repos import live_group_queries
    membership = live_group_queries.member_keys(established_modes['store'].conn)
    assert len(set(membership.values())) >= 3
    assert len(membership) == 80


@pytest.fixture(scope='module')
def established_rankings(established_modes):
    established_modes['expected_rankings'] = real_rankings(established_modes['store'])
    return established_modes


def real_rankings(store):
    pool_composition.scheduled(store, 2000)
    while store.recommendations.repository.sweep_underway():
        recording_ranking.run_batch(store, 2000)
    return {lane: store.recommendations.candidate_page('home', 'all', lane)['tracks']
            for lane in mode_rules.CARD_SURFACES}


def test_established_surface_rankers_return_real_playable_candidates(established_rankings):
    rankings = established_rankings['expected_rankings']
    assert set(rankings) == {'wheelhouse', 'explore', 'comfort', 'fresh'}
    assert rankings['wheelhouse']
    assert all(item['key'] and item['video_id'] for pool in rankings.values() for item in pool)


@pytest.fixture(scope='module')
def background_generation(established_rankings):
    state = established_rankings
    state['prepared'] = model_composition.preparation(state['store']).rebuild(2000)
    assert state['prepared'] is not None
    return state


def test_background_fit_matches_all_four_independently_fitted_vector_spaces(background_generation):
    state = background_generation
    for space, expected in state['expected'].items():
        rows = state['prepared']['vectors'][space]
        assert dict(rows).keys() == expected.keys()
        for key, blob in rows:
            np.testing.assert_allclose(np.frombuffer(blob, np.float32),
                                       np.frombuffer(expected[key], np.float32), atol=1e-6)
    assert not state['store'].rec_refresh.has_pending_changes()


@pytest.fixture(scope='module')
def background_rankings(background_generation):
    state = background_generation
    state['actual_rankings'] = real_rankings(state['store'])
    return state


def test_background_surface_rankers_keep_every_ordered_candidate_and_score(background_rankings):
    state = background_rankings
    for surface, expected in state['expected_rankings'].items():
        assert state['actual_rankings'][surface] == expected
