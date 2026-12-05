"""Check collaborator identity on the captured library used for On Air review."""

from contextlib import closing

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.core.store import Store
from yt_playlist.rec.artist_variety import members


def test_rita_collaborations_have_shared_credits_in_current_library():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        rows = [dict(row) for row in store.conn.execute(
            "SELECT identity_key key,title,artist FROM recordings "
            "WHERE artist LIKE 'Rita Pay%' OR effective_artist LIKE 'Rita Pay%' "
            "ORDER BY id")]
        credits = store.artists.track_keys(keys=[row['key'] for row in rows])
        for row in rows:
            row['artist_ids'] = sorted(credits.get(row['key'], ()))
        by_title = {row['title']: row for row in rows}
        examples = {title: row for title, row in by_title.items()
                    if title and (title.startswith('Juna') or title.startswith('El Marabino')
                                  or title.startswith('Si Entras') or title.startswith('Un tros'))}
        if len(examples) < 3:
            pytest.skip('The captured library no longer has the Rita collaboration examples')
        print('RITA_CREDIT_EXAMPLES=' + repr(examples))
        assert len({row['artist'] for row in examples.values()}) >= 2
        assert set.intersection(*(set(members(row)) for row in examples.values()))
