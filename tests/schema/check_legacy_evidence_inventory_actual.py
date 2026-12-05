"""Check archive retirement on a private copy of the installed Library."""

from contextlib import closing
import hashlib
import json
import sqlite3
from types import SimpleNamespace

import pytest

from tests.library_image.fixtures import managed_database
from tests.legacy_journal_fixture import legacy_journal_page
from yt_playlist.controllers.managed_file_retention import ManagedFileRetention
from yt_playlist.core import fao, file_paths
from yt_playlist.core.managed_file_candidates import Orphans
from yt_playlist.core.store import Store
from yt_playlist.repos.managed_file_retention import ManagedFileRetentionRepo


def _current_offer_fingerprint(conn):
    digest = hashlib.sha256()
    for table in ('albums', 'artists', 'recordings'):
        for row in conn.execute(
                f'SELECT id,discovery_views,earlier_offer_count,earlier_first_shown,'
                f'earlier_last_shown FROM {table} ORDER BY id'):
            digest.update(json.dumps((table, *row), separators=(',', ':')).encode())
    served = conn.execute('SELECT count(*) FROM rec_served_impressions').fetchone()[0]
    return digest.hexdigest(), served


def test_upgrade_retires_journal_roots_and_preserves_current_offers():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed Library snapshot')
    with closing(sqlite3.connect(path)) as conn:
        before = _current_offer_fingerprint(conn)
        roots = conn.execute("SELECT key FROM settings WHERE key LIKE 'retained_%_publication'").fetchall()

    store = Store(path)
    try:
        store.init_schema()
        conn = store.conn
        assert conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] >= 257
        assert not conn.execute("SELECT 1 FROM settings WHERE key LIKE 'retained_%_publication'").fetchone()
        assert not conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='archive_evidence_files'").fetchone()
        assert _current_offer_fingerprint(conn) == before
        store.settings.set_setting('archive_retirement_probe', 'ready')
        assert store.settings.get_setting('archive_retirement_probe') == 'ready'
        store.settings.delete_setting('archive_retirement_probe')

        # Exercise the real SQL owner and FAO deletion on this private snapshot.
        root = file_paths.directory(conn, 'legacy-journals')
        page = legacy_journal_page(root, 'discovery', {'orphan': {'state': 'retained'}})
        work = Orphans(((root, 'legacy-journals'),))
        info = fao.read(page).info
        work.candidates = lambda _now: iter(((root, 'legacy-journals', page, info),))
        owner = ManagedFileRetention(SimpleNamespace(_managed_file_orphans=work),
                                     ManagedFileRetentionRepo(store), (), ())
        try:
            assert owner.maintain(10**10) == 1
            assert not page.exists()
        finally:
            owner.close()
        assert not conn.execute('PRAGMA foreign_key_check').fetchone()
        print({'schema_change': conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0],
               'retired_roots': len(roots),
               'current_offer_fingerprint': before[0], 'served_impressions': before[1],
               'journal_page_collected': True})
    finally:
        store.conn.close()
