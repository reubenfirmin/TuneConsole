"""Regression and equivalence tests for #2686 slow SQL optimizations."""
import json

from tests.conftest import seed_catalog_track
from yt_playlist.core.migrations.optimize_listening_and_playback_queries import ARTIST_FIRST_PLAY_BRANCH_SQL


def test_2686_trends_first_play_map_artist_matches_view_including_redirects(store):
    account_id = store.accounts.upsert_account('Main', None, True)
    canonical_artist = store.artists.ensure_artist('Canonical')
    alias_artist = store.artists.ensure_artist('Alias')

    r1 = seed_catalog_track(store, 'k1', 'Song A', 'Canonical', video_id='vid-a')
    r2 = seed_catalog_track(store, 'k2', 'Song B', 'Alias', video_id='vid-b')
    with store.conn:
        store.conn.execute(
            'UPDATE artists SET redirect_artist_id=?, redirect_created_at=100.0 WHERE id=?',
            (canonical_artist, alias_artist),
        )
    store.history.import_play_events(account_id, [('k1', 'vid-a', 1_700_200_000.0), ('k2', 'vid-b', 1_700_000_000.0)])

    expected = {r['id_key']: r['first_day'] for r in store.conn.execute(ARTIST_FIRST_PLAY_BRANCH_SQL).fetchall()}
    actual = store.trends.first_play_map('artist')
    assert actual == expected
    assert f'@artist:{canonical_artist}' in actual
    assert r1 != r2


def test_2686_deep_cuts_respects_library_scope_duration_and_representative_order(store):
    account_id = store.accounts.upsert_account('Main', None, True)
    # Library artist with >2 plays across tracks: both tracks qualify.
    e_hi = store.tracks.upsert_track('lib-hi', 'Hit Song', 'Heavy Artist', 'Album', 200)
    e_lo = store.tracks.upsert_track('lib-lo', 'Deep Song', 'Heavy Artist', 'Album', 210)
    # Over-duration track from the same artist must be excluded cleanly.
    store.tracks.upsert_track('lib-long', 'Long Song', 'Heavy Artist', 'Album', 2000)

    k_hi = store.tracks.catalog_subject(e_hi)['identity_key']
    k_lo = store.tracks.catalog_subject(e_lo)['identity_key']
    store.history.import_play_events(
        account_id,
        [(k_hi, 'lib-hi', 1_700_000_000.0 + d * 86400) for d in range(5)]
        + [(k_lo, 'lib-lo', 1_700_500_000.0)],
    )

    cuts = store.rec_candidates.repository.deep_cuts(maximum_duration=900, minimum_artist_plays=3, limit=10)
    assert [row['key'] for row in cuts] == [k_lo]
    assert cuts[0]['plays'] == 1
    assert cuts[0]['artist_plays'] == 6


def test_2686_select_candidates_handles_unattempted_fast_path_and_mixed_fallback(store):
    ids = []
    for index in range(5):
        eid = store.tracks.upsert_track(f'enr-{index}', f'Track {index}', f'Artist {index}', 'Album', 180)
        ids.append(store.tracks.catalog_subject(eid)['recording_id'])

    # Mark the first 2 recordings as previously attempted in this cycle; the remaining 3 are unattempted.
    with store.conn:
        store.conn.executemany(
            "INSERT INTO enrichment_provider_state(recording_id,provider,cycle,at,status,failures,retry_at,error,queued) "
            "VALUES (?,'lastfm',-1,?,'no_match',0,0,'',0)",
            [(ids[0], 100.0), (ids[1], 200.0)],
        )

    prios = json.dumps(ids)
    providers = ['musicbrainz', 'deezer']
    now = 500.0

    # Fast path: limit=2 stops on the first 2 unattempted recordings in priority order.
    page0 = store.enrichment_queue.repository.select_candidates(2, 0, priorities=prios, providers=providers, now=now)
    assert [row['recording_id'] for row in page0] == [ids[2], ids[3]]

    # Mixed fallback: limit=4 consumes all 3 unattempted first, then oldest attempted (ids[0]).
    all_four = store.enrichment_queue.repository.select_candidates(4, 0, priorities=prios, providers=providers, now=now)
    assert [row['recording_id'] for row in all_four] == [ids[2], ids[3], ids[4], ids[0]]

    # Non-zero offset across boundary returns oldest attempted items accurately.
    tail = store.enrichment_queue.repository.select_candidates(2, 3, priorities=prios, providers=providers, now=now)
    assert [row['recording_id'] for row in tail] == [ids[0], ids[1]]
