"""Verify #2612 Clusters search isolation and bounded expansion topn."""
from unittest.mock import Mock

import numpy as np

from yt_playlist.controllers.clusters import ClusterQuery
from yt_playlist.core.worker_coordinator import WorkerCoordinator


def _unit_bytes(vals):
    arr = np.asarray(vals, dtype=np.float32)
    arr /= np.linalg.norm(arr)
    return arr.tobytes()


def test_cluster_seed_matches_runs_as_snapshot_read_under_coordinator(file_backed_store):
    store = file_backed_store
    iid = store.accounts.upsert_account('main', None, True)
    eid1 = store.tracks.upsert_track('cl1', 'Solar Echo', 'Neon Wave', 'Alb', 180)
    eid2 = store.tracks.upsert_track('cl2', 'Solar Drift', 'Neon Wave', 'Alb', 190)
    k1 = store.tracks.catalog_subject(eid1)['identity_key']
    k2 = store.tracks.catalog_subject(eid2)['identity_key']
    # Non-Library observed track with a vector must stay excluded (#1363).
    outside = store.tracks.observe_track('cl_out', 'Solar Outside', 'Neon Outside', album='Alb', duration_s=180)
    pl = store.playlists.upsert_playlist(iid, 'PL-CL', 'Solar Favorites', 2, 'h', 1.0)
    store.playlists.set_playlist_tracks(pl, [eid1, eid2])
    store.rec_model.replace_rec_vectors([
        (k1, _unit_bytes([1.0, 0.0, 0.0, 0.0])),
        (k2, _unit_bytes([0.9, 0.2, 0.0, 0.0])),
        (outside, _unit_bytes([0.8, 0.3, 0.0, 0.0])),
    ])

    coordinator = WorkerCoordinator(store)
    try:
        song_pl = coordinator.submit(lambda: store.cluster_evidence.seed_matches('solar', limit=6)).result(15)
        artist = coordinator.submit(lambda: store.cluster_evidence.seed_matches('neon', limit=6)).result(15)
    finally:
        coordinator.shutdown()
        assert coordinator.join(5)

    assert {s.key for s in song_pl.songs} == {k1, k2}
    assert all(s.key != outside for s in song_pl.songs)
    assert [p.name for p in song_pl.playlists] == ['Solar Favorites']
    assert [a.name for a in artist.artists] == ['Neon Wave']
    assert set(artist.artists[0].keys) == {k1, k2}
    eligible = store.cluster_evidence.playable_recordings([k1, k2, outside], maximum_duration=180, include_new=True)
    assert set(eligible) == {k1}


def test_cluster_expansion_bounds_topn_when_unrelated_version_groups_exist():
    memberships = {f'unrelated-{i}': [f'manual:{i}'] for i in range(2500)}
    memberships['seed'] = ['manual:seed']
    memberships['seed-alt'] = ['manual:seed']
    rows = {
        str(i): {'recording_id': i+1, 'in_library': True, 'genre': 'Jazz',
                 'title': f'Song {i}', 'artist': 'Artist', 'album': f'Alb {i}', 'thumbnail': None}
        for i in range(6)
    }
    evidence = Mock(spec_set=['playable_recordings'])
    evidence.playable_recordings.side_effect = lambda keys, **_: {k: rows[k] for k in keys if k in rows}
    genres = Mock(spec_set=['feature_axes'])
    genres.feature_axes.return_value = {'Jazz': ('jazz', None)}
    expand = Mock(return_value=[(str(i), 0.9 - i * 0.05) for i in range(6)])
    command = ClusterQuery(
        Mock(), genres, evidence, maximum_duration=600,
        rank_candidates=expand, geometry=Mock(),
        version_policy=lambda: {'confirmed_memberships': memberships, 'membership_revision': '1'},
    )
    payload, _ = command.expansion({
        'pos_keys': ['seed'],
        'central_seeds': [{'kind': 'song', 'keys': ['seed']}],
        'k': 6,
    })
    assert len(payload['ring']) == 6
    # Unrelated library groups (2500) must not inflate topn; only the 1 occupied peer ('seed-alt') is added.
    assert expand.call_args.kwargs['topn'] == 25
