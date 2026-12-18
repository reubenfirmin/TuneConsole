"""Check historical provenance and retained data on a private installed snapshot."""
from contextlib import closing
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.composition.store import Store
from yt_playlist.repos import radio_provenance, served_facts
from yt_playlist.repos.state_document_files import RECIPES, PROVIDERS


def _facts(conn):
    return {
        'origins': set(radio_provenance.ids(conn)),
        'drafts': {rid: RECIPES.read(conn, f'draft:{rid}')
                   for rid, in conn.execute('SELECT id FROM road_trip_recipes')},
        'requests': {rid: (status, units, PROVIDERS.read(conn, f'description:{rid}'))
                     for rid, status, units in conn.execute('SELECT id,status,units FROM album_description_requests')},
        'impressions': conn.execute('SELECT count(*) FROM rec_served_impressions').fetchone()[0],
        'diagnostics': {row['id']: served_facts.diagnostic(conn, row) for row in conn.execute(
            'SELECT * FROM rec_served_impressions WHERE diagnostic_expired=0')},
    }


def test_installed_cutovers_and_restart():
    path = managed_database(report={})
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    check_retained_data(path)


def check_retained_data(path):
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        original = _facts(conn)
    for _ in range(2):
        store = Store(path)
        with closing(store.conn) as conn:
            store.init_schema()
            assert _facts(conn) == original
            assert conn.execute('SELECT count(policy_kind) FROM rec_served_impressions').fetchone()[0] == original['impressions']
            assert not conn.execute('PRAGMA foreign_key_check').fetchall()
