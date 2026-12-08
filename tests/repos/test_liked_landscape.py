"""Current likes may outlive a recording's Library membership."""
import pytest

from tests.conftest import seed_catalog_track
from tests.group_support import publish_keyed
from yt_playlist.composition.taste_composition import liked_landscape
from yt_playlist.repos import live_group_queries, recording_neighbor_edges


def test_unscoped_liked_recording_does_not_inherit_an_old_group(store):
    keys = [f'jazz {index}|artist {index}' for index in range(8)]
    for index, key in enumerate(keys):
        seed_catalog_track(store, key, f'Jazz {index}', f'Artist {index}',
                           video_id=f'jazz-{index}', genre='Jazz')
    publish_keyed(store, [('Jazz', keys, .1)])
    for key in keys[:2]:
        store.rec_model.record_feedback('for_you', key, 'like', now=1)
    with store.conn:
        store.conn.execute('''UPDATE track_sources SET library_origin=NULL
            WHERE recording_id=(SELECT id FROM recordings WHERE identity_key=?)''', (keys[1],))
    rows = store.listening_analytics.liked_landscape(1)
    assert sum(row[3] for row in rows) == 2
    assert sum(row[3] for row in rows if row[0] == 'jazz') == 2
    assert sum(row[3] for row in rows if row[1] is not None) == 1


def test_liked_group_views_share_current_library_crossings(store):
    jazz = [f'jazz {index}|artist {index}' for index in range(8)]
    techno = [f'techno {index}|artist {index}' for index in range(8)]
    for index, key in enumerate(jazz + techno):
        seed_catalog_track(store, key, f'Song {index}', f'Artist {index}',
                           video_id=f'landscape-{index}', genre='Jazz' if index < 8 else 'Techno')
    publish_keyed(store, [('Jazz', jazz, .1), ('Techno', techno, .9)])
    for key in (jazz[0], techno[0]):
        store.rec_model.record_feedback('for_you', key, 'like', now=1)
    rows = store.listening_analytics.liked_landscape(1)
    groups = {row[1] for row in rows if row[1] is not None}
    assert len(groups) == 2
    left, right = [store.conn.execute('SELECT id FROM recordings WHERE identity_key=?', (key,)).fetchone()[0]
                   for key in (jazz[-1], techno[-1])]
    left2 = store.conn.execute('SELECT id FROM recordings WHERE identity_key=?', (jazz[-2],)).fetchone()[0]
    with store.conn:
        recording_neighbor_edges.update_pairs(store.conn, put=[
            (min(left, right), max(left, right), .82, .7, bytes(32), 1),
            (min(left2, right), max(left2, right), .22, .3, bytes(32), 1)])
    graph_links = store.listening_analytics.liked_group_crossings(groups)
    assert len(graph_links) == 1
    assert graph_links[0][:2] == tuple(sorted(groups))
    # The shared right endpoint contributes its .82/.7 edge once. Together
    # with the two left endpoints the member-weighted score is 1.214 / 1.7.
    expected = (.82 * .7 * 2 + .22 * .3) / (2 * .7 + .3)
    assert graph_links[0][2:] == (pytest.approx(expected), pytest.approx(1.7 / 16))
    visual = liked_landscape(store, 1)
    assert visual['graph']['edges'] == [[*sorted(groups), pytest.approx(expected), pytest.approx(1.7 / 16)]]
    with store.conn:
        store.conn.execute('UPDATE track_sources SET library_origin=NULL WHERE recording_id=?', (right,))
    assert store.listening_analytics.liked_group_crossings(groups) == []
    techno_group = store.conn.execute('SELECT group_id FROM group_members WHERE recording_id=?',
                                     (right,)).fetchone()[0]
    with store.conn:
        store.conn.executemany('''UPDATE track_sources SET library_origin=NULL
            WHERE recording_id=(SELECT id FROM recordings WHERE identity_key=?)''',
            [(key,) for key in techno[:-1]])
    assert techno_group not in {row[1] for row in store.listening_analytics.liked_landscape(1)}


def test_liked_crossings_skip_unliked_groups_without_losing_unliked_member_evidence(store):
    groups = []
    for name in ('Jazz', 'Techno', 'Ambient'):
        keys = [f'{name.lower()} {index}|artist' for index in range(2)]
        for index, key in enumerate(keys):
            seed_catalog_track(store, key, f'{name} {index}', 'Artist',
                               video_id=f'{name}-{index}')
        groups.append((name, keys, .5))
    publish_keyed(store, groups)
    for _name, keys, _character in groups[:2]:
        store.rec_model.record_feedback('for_you', keys[0], 'like', now=1)
    ids = [store.conn.execute('SELECT id FROM recordings WHERE identity_key=?',
                             (keys[1],)).fetchone()[0] for _name, keys, _character in groups]
    with store.conn:
        recording_neighbor_edges.update_pairs(store.conn, put=[
            (min(a, b), max(a, b), score, .8, bytes(32), 1)
            for a, b, score in ((ids[0], ids[1], .6), (ids[0], ids[2], .99), (ids[1], ids[2], .99))])
    visual = liked_landscape(store, 1)
    liked_ids = {node['id'] for node in visual['graph']['nodes']}
    all_crossings = live_group_queries._group_crossings(store.conn)
    assert len(all_crossings) == 3
    assert len(liked_ids) == 2
    assert visual['graph']['edges'] == [list(row) for row in all_crossings
                                      if row[0] in liked_ids and row[1] in liked_ids]
    # Neither endpoint supplying this comparison was liked. The other members
    # still count towards support: two .8 endpoints divided by four members.
    assert visual['graph']['edges'][0][2:] == [pytest.approx(.6), pytest.approx(.4)]
    assert store.listening_analytics.liked_group_crossings([]) == []
