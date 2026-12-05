"""Opt-in check of the liked-song visual against a private actual-library snapshot."""
from contextlib import closing
from time import perf_counter, time

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.core.store import Store
from yt_playlist.library.taste_composition import liked_landscape


def test_current_likes_are_counted_once_in_both_lenses():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = time()
        expected = store.conn.execute('''SELECT count(DISTINCT item_key) FROM rec_feedback
            WHERE kind='like' AND artist_id IS NULL AND created_at<=?''', (now,)).fetchone()[0]
        start = perf_counter()
        visual = liked_landscape(store, now)
        elapsed = perf_counter() - start
        assert visual['total'] == expected
        assert 0 <= visual['genre_known'] <= expected
        assert 0 <= visual['group_mapped'] <= expected
        assert visual['group_count'] > 0
        assert sum(row['count'] for row in visual['groups']) == visual['group_mapped']
        assert sum(row['count'] for row in visual['families']) == visual['genre_known']
        likes = {node['id']: node['likes'] for node in visual['graph']['nodes']}
        assert sum(likes.values()) == visual['group_mapped']
        print({'likes': expected, 'known_genres': visual['genre_known'],
               'placed_groups': visual['group_mapped'], 'groups': visual['group_count'],
               'group_links': len(visual['graph']['edges']),
               'query_seconds': round(elapsed, 3)})
