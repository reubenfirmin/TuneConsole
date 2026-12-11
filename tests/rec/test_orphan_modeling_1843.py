"""Focused tests for #1843 natural basket recovery and post-SVD solo orphan placement."""
import numpy as np
import pytest

from tests.enrichment_support import seed_enrichment
from yt_playlist.composition import model_composition
from yt_playlist.rec import evidence_baskets, model_calculations


def test_split_group_preserves_all_members_in_bounded_decade_subbaskets():
    keys = [f'track_{i:03d}|artist' for i in range(65)]
    years = {}
    for i, key in enumerate(keys):
        if i < 20:
            years[key] = '1994'
        elif i < 64:
            years[key] = '2005'
        else:
            years[key] = '2018'  # single-track decade leftover

    baskets = evidence_baskets.split_group(keys, years, cap=25)
    assert len(baskets) >= 3
    # Every sub-basket has at least 2 members and no member is dropped.
    assert all(len(b) >= 2 for b in baskets)
    flattened = [k for b in baskets for k in b]
    assert sorted(flattened) == sorted(keys)
    # 1990s stayed in one 20-track basket (+ the 1 leftover = 21 <= 25); 2000s (44) split into 25 + 19.
    assert max(len(b) for b in baskets) <= 25
    # Deterministic across calls.
    assert evidence_baskets.split_group(reversed(keys), years, cap=25) == baskets


def test_coherent_large_playlist_admitted_while_heterogeneous_catchall_stays_excluded(store):
    iid = store.accounts.upsert_account('main', None, True)
    # Seed 125 coherent synthwave tracks (>120 catchall floor) and 125 heterogeneous tracks.
    coherent_ids = []
    for i in range(125):
        tid = store.tracks.upsert_track(f'coh{i:03d}', f'Synth {i}', f'SoloSynth{i}', f'SingleS{i}', 200)
        seed_enrichment(store, tid, 'Synthwave', '2022')
        coherent_ids.append(tid)
    p_coh = store.playlists.upsert_playlist(iid, 'PCOH', 'Synthwave Vault', 125, 'h1', 1.0)
    store.playlists.set_playlist_tracks(p_coh, coherent_ids)

    mixed_genres = ('Rock', 'Jazz', 'Classical', 'Hip-Hop', 'Folk')
    mixed_ids = []
    for i in range(125):
        tid = store.tracks.upsert_track(f'mix{i:03d}', f'Mixed {i}', f'SoloMix{i}', f'SingleM{i}', 200)
        seed_enrichment(store, tid, mixed_genres[i % len(mixed_genres)], str(1970 + (i % 5) * 10))
        mixed_ids.append(tid)
    p_mix = store.playlists.upsert_playlist(iid, 'PMIX', 'Liked Music', 125, 'h2', 1.0)
    store.playlists.set_playlist_tracks(p_mix, mixed_ids)

    baskets = store.rec_evidence.rec_baskets()
    basket_sets = [set(b) for b in baskets]
    coh_keys = {store.tracks.identity_key_for_video(f'coh{i:03d}') for i in range(125)}
    mix_keys = {store.tracks.identity_key_for_video(f'mix{i:03d}') for i in range(125)}

    assert coh_keys in basket_sets
    assert mix_keys not in basket_sets

    # basket_summary must stay in exact lockstep with rec_baskets().
    all_keys = coh_keys | mix_keys
    eligible = store.rec_evidence.eligible_keys()
    grouped = {k for b in baskets for k in b}
    expected = (len(baskets), {
        'excluded': len(all_keys - eligible),
        'no_group': len((all_keys & eligible) - grouped),
        'awaiting_model': len(all_keys & grouped),
    })
    assert store.rec_evidence.basket_summary(all_keys) == expected


def test_oversized_artist_album_and_fine_genre_decade_match_basket_summary(store):
    # 55 tracks by one prolific artist (> ARTIST_CAP=50) across two decades, plus 35 on one album (>30),
    # plus 85 Rock tracks (over CONTENT_CAP=80 for family) where 5 share sub-genre 'Shoegaze' in 1990s.
    for i in range(55):
        tid = store.tracks.upsert_track(f'pa{i:03d}', f'Track {i}', 'Prolific Artist',
                                        'Big Box Set' if i < 35 else f'Single {i}', 210)
        seed_enrichment(store, tid, 'Rock', '1995' if i < 30 else '2004')
    for i in range(30):
        tid = store.tracks.upsert_track(f'rk{i:03d}', f'Rock {i}', f'RockArtist{i}', f'RockAlb{i}', 210)
        seed_enrichment(store, tid, 'Shoegaze' if i < 5 else 'Rock', '1993')

    baskets = store.rec_evidence.rec_baskets()
    grouped = {k for b in baskets for k in b}
    # All 55 tracks by Prolific Artist are grouped via decade-split artist/album baskets.
    prolific_keys = {store.tracks.identity_key_for_video(f'pa{i:03d}') for i in range(55)}
    assert prolific_keys <= grouped
    # All 5 Shoegaze 1990s solo tracks are grouped via the fine-grained (exact_genre, decade) basket
    # even though broad Rock (>80) and 1990s (>80) exceeded CONTENT_CAP=80.
    shoegaze_keys = {store.tracks.identity_key_for_video(f'rk{i:03d}') for i in range(5)}
    assert shoegaze_keys <= grouped

    all_keys = prolific_keys | {store.tracks.identity_key_for_video(f'rk{i:03d}') for i in range(30)}
    eligible = store.rec_evidence.eligible_keys()
    expected = (len(baskets), {
        'excluded': len(all_keys - eligible),
        'no_group': len((all_keys & eligible) - grouped),
        'awaiting_model': len(all_keys & grouped),
    })
    assert store.rec_evidence.basket_summary(all_keys) == expected


def test_post_svd_places_meaningful_solo_orphans_without_perturbing_core_or_projecting_year_only(store):
    iid = store.accounts.upsert_account('main', None, True)
    store.settings.set_setting('rec_dim', '8')
    store.settings.set_setting('rec_embed_method', 'svd')

    # Core corpus of 24 tracks across two distinct genre clusters in two playlists (enough for dim=8 + margin 5).
    p_elec = store.playlists.upsert_playlist(iid, 'PE', 'Electro Set', 12, 'he', 1.0)
    p_jazz = store.playlists.upsert_playlist(iid, 'PJ', 'Jazz Set', 12, 'hj', 1.0)
    elec_tids, jazz_tids = [], []
    for i in range(12):
        tid = store.tracks.upsert_track(f'el{i:02d}', f'Electro {i}', f'EArtist{i % 4}', f'EAlb{i % 3}', 200)
        seed_enrichment(store, tid, 'Electro', '2021')
        elec_tids.append(tid)
    for i in range(12):
        tid = store.tracks.upsert_track(f'jz{i:02d}', f'Jazz {i}', f'JArtist{i % 4}', f'JAlb{i % 3}', 200)
        seed_enrichment(store, tid, 'Jazz', '1965')
        jazz_tids.append(tid)
    store.playlists.set_playlist_tracks(p_elec, elec_tids)
    store.playlists.set_playlist_tracks(p_jazz, jazz_tids)

    # Create 85 filler tracks in Ambient + 2021 so broad 2020s decade (>80) exceeds CONTENT_CAP=80,
    # keeping our test solo tracks genuinely ungrouped by Stage 1 baskets.
    for i in range(85):
        tid = store.tracks.upsert_track(f'amb{i:03d}', f'Amb {i}', f'AmbArt{i}', f'AmbAlb{i}', 200)
        seed_enrichment(store, tid, 'Ambient', '2021')

    # Solo orphan 1: has genre ('Ambient' -> >80 so ungrouped, meaningful genre feature -> MUST be placed!)
    # Wait: give it 'Electro' via a 85-track Electro group? Even simpler: seed solo_elec with genre='Electro'
    # and year='2021' won't join Electro because Electro has 12+1 <= 80; instead give solo_amb genre='Ambient'
    # where Ambient has 85+1 > 80 AND Ambient+2020s has 85+1 > 80, AND put 2 Ambient tracks in p_elec so
    # Ambient has core modeled anchors!
    store.playlists.set_playlist_tracks(p_elec, elec_tids + [
        store.tracks.track_ids_for_videos(['amb000', 'amb001'])['amb000'],
        store.tracks.track_ids_for_videos(['amb000', 'amb001'])['amb001'],
    ])
    solo_genre_tid = store.tracks.upsert_track('solo_g', 'Solo Genre', 'UniqueG', 'UniqueGA', 200)
    seed_enrichment(store, solo_genre_tid, 'Ambient', '2021')

    # Solo orphan 2: year-only (no genre, no audio) -> MUST NOT be placed!
    solo_year_tid = store.tracks.upsert_track('solo_y', 'Solo Year', 'UniqueY', 'UniqueYA', 200)
    seed_enrichment(store, solo_year_tid, '', '2021')

    # Solo orphan 3: zero features (no genre, no year, no audio) -> MUST NOT be placed!
    store.tracks.upsert_track('solo_0', 'Solo Empty', 'Unique0', 'Unique0A', 200)

    # Excluded track: over max_track_minutes (3000s > 1200s) with genre -> MUST NOT be placed!
    excl_tid = store.tracks.upsert_track('excl_long', 'Long Mix', 'UniqueL', 'UniqueLA', 3000)
    seed_enrichment(store, excl_tid, 'Ambient', '2021')

    solo_genre_key = store.tracks.identity_key_for_video('solo_g')
    solo_year_key = store.tracks.identity_key_for_video('solo_y')
    solo_empty_key = store.tracks.identity_key_for_video('solo_0')
    excl_key = store.tracks.identity_key_for_video('excl_long')

    with store.read_view() as reader:
        captured = model_composition.capture(reader)

    basket_keys = {k for b in captured.baskets for k in b}
    assert solo_genre_key not in basket_keys
    assert solo_year_key not in basket_keys
    assert solo_empty_key not in basket_keys
    assert excl_key not in captured.eligible_keys

    # Baseline core SVD vectors (with empty eligible_keys -> no Stage 2 placement)
    core_only = model_calculations.calculate(
        model_calculations.replace(captured, eligible_keys=frozenset()), now=1000.0
    )
    core_map = {k: np.frombuffer(b, dtype=np.float32) for k, b in core_only['vectors']['rec_vectors']}

    # Full Stage 2 calculation
    full = model_calculations.calculate(captured, now=1000.0)
    full_map = {k: np.frombuffer(b, dtype=np.float32) for k, b in full['vectors']['rec_vectors']}

    # Core SVD vectors are byte-for-byte identical (zero perturbation!).
    for key, vec in core_map.items():
        assert np.array_equal(full_map[key], vec)

    # Genre solo orphan is placed as a unit vector near its Ambient anchors in p_elec!
    assert solo_genre_key in full_map
    placed_vec = full_map[solo_genre_key]
    assert np.linalg.norm(placed_vec) == pytest.approx(1.0, abs=1e-4)
    amb_anchor = full_map[store.tracks.identity_key_for_video('amb000')]
    jazz_anchor = full_map[store.tracks.identity_key_for_video('jz00')]
    assert float(placed_vec @ amb_anchor) > float(placed_vec @ jazz_anchor)

    # Bare year-only, zero-feature, and excluded tracks are NOT placed.
    assert solo_year_key not in full_map
    assert solo_empty_key not in full_map
    assert excl_key not in full_map
