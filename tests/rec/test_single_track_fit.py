"""The published relationship models also serve partially covered libraries."""
from tests.model_refresh_support import seed
from yt_playlist.composition import model_composition, taste_composition
from yt_playlist.rec import artist_model, cluster_ranking, embed


def test_rebuild_serves_track_clusters_artist_and_coverage(file_backed_store):
    store = file_backed_store
    seed(store)
    store.tracks.upsert_track('solo', 'Unlinked', 'Isolated', None, 200)
    assert store.rec_model.rec_vectors_count() == 0
    prepared = model_composition.preparation(store).rebuild(2000)
    assert prepared['vectors']['rec_vectors'] and prepared['vectors']['rec_artist_vectors']
    assert store.rec_model.recording_state().fit_fingerprint
    assert store.rec_model.artist_state().fit_fingerprint
    seed_key = 'song 000|artist 0'
    modeled = {key for key, _ in store.rec_model.get_rec_vectors()}
    for matches in (embed.track_neighbors(store, seed_key),
                    cluster_ranking.rank_candidates(store, [seed_key])):
        assert matches and all(key in modeled and key != seed_key for key, _ in matches)
    artists, _, _ = artist_model.load_artist_vectors(store)
    assert len(artists) == 96
    neighbors = artist_model.ranked_artist_neighbors(store, [artists[0]])
    assert neighbors and all(n.key in artists and n.key != artists[0] for n in neighbors)
    _, queries = taste_composition.taste(store)
    status = queries.model_status()
    assert status['tracks_total'] == 97
    assert status['vectors'] == len(modeled) == 96
    assert status['unmodeled'] == 1
