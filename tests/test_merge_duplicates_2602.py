"""Tests for #2602: /merge alternate-version grouping, contiguous placement, and Only picking."""
from types import SimpleNamespace

import pytest

from tests.conftest import FakeClient, _track
from tests.web_support import _client, complete_merge_update
from yt_playlist.controllers.merge_drafts import edit, member_tracks, ordered
from yt_playlist.repos import recording_relationships


def _pl(pid, title):
    return SimpleNamespace(id=pid, account_id=1, title=title, provider_playlist_id=f'PL{pid}')


def test_member_tracks_groups_alternate_versions_and_orders_contiguously():
    p1 = _pl(1, 'Train A')
    p2 = _pl(2, 'Train B')
    seq_a = [
        ('k-open', 'v-open', 'Opening', 'Artist One', 200, 1, 1),
        ('k-mid', 'v-mid', 'Middle', 'Artist Two', 210, 1, 2),
        ('k-lg-617', 'v-lg-617', 'L&G Psychedelic', 'Almunia', 377, 1, 3),
        ('k-end', 'v-end', 'Closing', 'Artist Three', 220, 1, 4),
    ]
    seq_b = [
        ('k-open', 'v-open', 'Opening', 'Artist One', 200, 1, 1),
        ('k-lg-554', 'v-lg-554', 'L&G Psychedlic', 'Almunia', 354, 1, 5),
        ('k-unique-b', 'v-ub', 'Detour', 'Artist Four', 190, 1, 6),
        ('k-end', 'v-end', 'Closing', 'Artist Three', 220, 1, 4),
    ]
    members, tracks = member_tracks([p1, p2], {1: 'Main'}, [seq_a, seq_b])
    assert len(members) == 2

    by_title = {r['tid']: r for r in tracks}
    lg_a = by_title['k:k-lg-617']
    lg_b = by_title['k:k-lg-554']
    assert lg_a['alt_group'] is not None
    assert lg_a['alt_group'] == lg_b['alt_group']
    assert by_title['k:k-open']['alt_group'] is None
    assert by_title['k:k-unique-b']['alt_group'] is None

    # Under playlist order, 6:17 (later in A) sits right beside 5:54 (earlier in B), not at bottom.
    pl_rows = ordered(tracks, {'sort': 'playlist', 'mode': 'interleaved', 'pick': {}})
    pl_tids = [r['tid'] for r in pl_rows]
    idx_554 = pl_tids.index('k:k-lg-554')
    idx_617 = pl_tids.index('k:k-lg-617')
    assert abs(idx_554 - idx_617) == 1
    assert max(idx_554, idx_617) < pl_tids.index('k:k-end')

    # Under alpha sort, alternate versions also stay adjacent.
    alpha_tids = [r['tid'] for r in ordered(tracks, {'sort': 'alpha', 'mode': 'interleaved', 'pick': {}})]
    assert abs(alpha_tids.index('k:k-lg-554') - alpha_tids.index('k:k-lg-617')) == 1

    # Under ducks mode, a pair whose members span both playlists counts as shared (before odd ducks).
    ducks_tids = [r['tid'] for r in ordered(tracks, {'sort': 'playlist', 'mode': 'ducks', 'pick': {}})]
    assert abs(ducks_tids.index('k:k-lg-554') - ducks_tids.index('k:k-lg-617')) == 1
    assert max(ducks_tids.index('k:k-lg-554'), ducks_tids.index('k:k-lg-617')) < ducks_tids.index('k:k-unique-b')
    assert max(ducks_tids.index('k:k-lg-554'), ducks_tids.index('k:k-lg-617')) < ducks_tids.index('k:k-mid')


@pytest.mark.parametrize('title,artist,grouped', [
    ('L&G Psychdelic', 'Almunia', True),
    ('L&G Psychedlc', 'Almunia', True),
    ('L&G Psychedelic', 'Almniaa', True),
    ('L&G Psychedlic (Live)', 'Almuni', True),
    ('L&G Psychedlc', 'Almuni', False),
    ('L&G Psychedlic', 'Almniaa', False),
    ('L&G Psychedelic', '', False),
    ('', 'Almunia', False),
])
def test_merge_shares_two_edits_between_title_and_artist(title, artist, grouped):
    _, tracks = member_tracks([_pl(1, 'A'), _pl(2, 'B')], {}, [
        [('long', 'v1', 'L&G Psychedelic', 'Almunia', 377, 1, 1)],
        [('short', 'v2', title, artist, 354, 1, 2)],
    ])
    assert len(tracks) == 2
    assert tracks[0]['alt_group'] == tracks[1]['alt_group']
    assert (tracks[0]['alt_group'] is not None) == grouped


def test_only_cannot_exclude_a_distant_song_through_a_chain_of_typos():
    members, tracks = member_tracks([_pl(1, 'A'), _pl(2, 'B')], {}, [
        [('first', 'v1', 'Sunrise', 'Almunia', 200, 1, 1),
         ('last', 'v3', 'Sunshine', 'Almunia', 300, 1, 3)],
        [('middle', 'v2', 'Sunrine', 'Almunia', 250, 1, 2)],
    ])
    params = edit({'excluded': [], 'pick': {}}, members, tracks, 'only', 'k:middle')
    assert len(params['excluded']) == 1


def test_edit_only_selects_one_version_switches_and_preserves_multi_select():
    p1, p2 = _pl(1, 'A'), _pl(2, 'B')
    members, tracks = member_tracks(
        [p1, p2],
        {1: 'Main'},
        [
            [('k-a', 'v-a', 'Song Name (Live)', 'Artist', 240, 1, 1)],
            [('k-b', 'v-b', 'Song Name', 'Artist', 210, 1, 2)],
        ],
    )
    params = {'excluded': [], 'pick': {}, 'sort': 'playlist', 'mode': 'interleaved', 'keep': '1'}

    p_only_a = edit(params, members, tracks, 'only', 'k:k-a')
    assert set(p_only_a['excluded']) == {'k:k-b'}

    p_only_b = edit(p_only_a, members, tracks, 'only', 'k:k-b')
    assert set(p_only_b['excluded']) == {'k:k-a'}

    p_both = edit(p_only_b, members, tracks, 'toggle', 'k:k-a')
    assert p_both['excluded'] == []


def test_merge_routes_render_version_group_border_only_button_and_apply(store):
    iid = store.accounts.upsert_account('main', None, True)
    a = store.playlists.upsert_playlist(iid, 'PLA', 'Train A', 4, 'ha', 1.0)
    b = store.playlists.upsert_playlist(iid, 'PLB', 'Train B', 4, 'hb', 1.0)

    t_open = store.tracks.upsert_track('v-open', 'Opening', 'Opener', None, 180, 1)
    t_mid = store.tracks.upsert_track('v-mid', 'Middle', 'MidArtist', None, 200, 1)
    t_lg_a = store.tracks.upsert_track('v-lga', 'L&G Psychedelic', 'Almunia', None, 377, 1)
    t_lg_b = store.tracks.upsert_track('v-lgb', 'L&G Psychedlic', 'Almunia', None, 354, 1)
    # Also test a catalog version_group relationship linking two differently named versions.
    t_vg_1 = store.tracks.upsert_track('v-vg1', 'Alpha Prelude', 'VG Artist', None, 250, 1)
    t_vg_2 = store.tracks.upsert_track('v-vg2', 'Omega Reprise', 'VG Artist', None, 140, 1)
    r_vg1 = store.tracks.catalog_subject(t_vg_1)['recording_id']
    r_vg2 = store.tracks.catalog_subject(t_vg_2)['recording_id']
    with store.conn.atomic():
        recording_relationships.link(
            store.conn, r_vg1, now=10.0, kind='version_group', other=r_vg2,
        )

    store.playlists.set_playlist_tracks(a, [t_open, t_mid, t_lg_a, t_vg_1])
    store.playlists.set_playlist_tracks(b, [t_open, t_lg_b, t_mid, t_vg_2])

    client = FakeClient(tracks={
        'PLA': [_track('v-open', 'Opening', 'Opener', 180),
                _track('v-mid', 'Middle', 'MidArtist', 200),
                _track('v-lga', 'L&G Psychedelic', 'Almunia', 377),
                _track('v-vg1', 'Alpha Prelude', 'VG Artist', 250)],
        'PLB': [_track('v-open', 'Opening', 'Opener', 180),
                _track('v-lgb', 'L&G Psychedlic', 'Almunia', 354),
                _track('v-mid', 'Middle', 'MidArtist', 200),
                _track('v-vg2', 'Omega Reprise', 'VG Artist', 140)],
    })
    c = _client(store, lambda: {iid: client})

    html = c.get(f'/merge?ids={a},{b}').text
    assert 'alt-group-row alt-group-first' in html
    assert 'alt-group-row alt-group-last' in html
    assert html.count('merge-only-btn') == 4  # two pairs -> 4 Only buttons total
    assert html.index('5:54') < html.index('Middle')
    assert html.index('6:17') < html.index('Middle')
    assert 'Omega Reprise' in html

    k_lga = 'k:' + store.tracks.catalog_subject(t_lg_a)['identity_key']
    k_lgb = 'k:' + store.tracks.catalog_subject(t_lg_b)['identity_key']
    upd_url = f'/merge/update?ids={a},{b}'

    picked = complete_merge_update(c, upd_url, data={'field': 'only', 'value': k_lgb}).text
    assert '5 / 6' in picked
    assert 'alt-group-row alt-group-first is-chosen' not in picked
    assert 'merge-only-btn is-chosen' in picked
    assert 'alt-group-row alt-group-last rowdel' in picked or 'rowdel alt-group-row alt-group-last' in picked

    switched = complete_merge_update(c, upd_url, data={'field': 'only', 'value': k_lga}).text
    assert '5 / 6' in switched

    # Applying the merge keeps only the selected 6:17 version and excludes 5:54.
    res = c.post(f'/merge/apply?ids={a},{b}')
    assert res.status_code == 200 and res.headers.get('hx-redirect')
    kept_videos = [e['primary_video_id'] for e in store.playlists.device_playlist(a)['entries']]
    assert 'v-lga' in kept_videos
    assert 'v-lgb' not in kept_videos
