"""Read-only local matching evidence from a private managed library snapshot."""

from contextlib import closing
import time

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.core.store import Store


def test_report_real_no_match_file():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        snapshot = store.tracks.load_local_music(time.time())
        rows = [row for row in snapshot.get('files', {}).values()
                if row.get('identity_evidence', {}).get('reason') == 'no_match']
        print('NO_MATCH_FILES=' + repr([{
            key: row.get(key) for key in ('file', 'title', 'artist', 'album', 'duration',
                                           'tagged', 'recording_tag', 'identity_evidence')
        } for row in rows]))
        assert rows
