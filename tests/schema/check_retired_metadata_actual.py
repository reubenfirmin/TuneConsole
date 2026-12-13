"""Verify post-upgrade directory cleanup on a private library."""
from contextlib import closing
import time

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.composition.store import Store
from yt_playlist.repos import metadata_runtime_files
from yt_playlist.repos.managed_file_candidates import Orphans


def test_retired_metadata_after_upgrade():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private library snapshot')
    store = Store(path)
    with closing(store.conn) as conn:
        store.init_schema()
        with closing(store.retention):
            root = metadata_runtime_files.directory(conn)
            retired = [root / name for name in ('alternatives', 'native', 'choices', 'conflicts', 'history')]
            locks = sum(1 for tree in retired for _ in tree.rglob('.fao.lock'))
            current = root / 'by-id'
            before = {p: p.stat().st_ino for p in current.glob('*/*.json')}
            assert before
            work = Orphans([(root, 'metadata-runtime')])
            with closing(work):
                now = time.time()
                while True:
                    list(work.candidates(now))
                    if work.paths is None:
                        break
            assert not any(tree.exists() for tree in retired)
            assert {p: p.stat().st_ino for p in current.glob('*/*.json')} == before
            print(f'Removed {locks} old locks and preserved {len(before)} current metadata files')
