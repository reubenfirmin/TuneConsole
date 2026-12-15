"""Check historical provenance and retained data on a private installed snapshot."""
from contextlib import closing
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.composition.store import Store
from yt_playlist.repos import radio_provenance, served_facts
from yt_playlist.repos.state_document_files import RECIPES, PROVIDERS


def test_installed_cutovers_and_restart():
    path = managed_database(report={})
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    with closing(sqlite3.connect(path)) as conn:
        version = conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0]
        keys = ('radio_unresolved_playlist_ids', 'content_preparation_full', 'home_genre_request')
        old = dict(conn.execute('SELECT key,value FROM settings WHERE key IN (?,?,?)', keys))
        origins = set(radio_provenance.ids(conn)) | set(json.loads(old.get(keys[0], '[]')))
        drafts = list(conn.execute('SELECT id,draft_selections FROM road_trip_recipes ORDER BY id'))
        paid = list(conn.execute('SELECT id,status,outcome_json,units FROM album_description_requests ORDER BY id'))
        count = conn.execute('SELECT count(*) FROM rec_served_impressions').fetchone()[0]
        traces = {}
        if 'provenance' in {r[1] for r in conn.execute('PRAGMA table_info(rec_served_impressions)')}:
            traces = dict(conn.execute('SELECT id,provenance FROM rec_served_impressions WHERE policy_kind IS NULL'))
            retained = dict(conn.execute("SELECT id,provenance FROM rec_served_impressions "
                "WHERE policy_kind IS NOT NULL AND diagnostic_expired=0 AND provenance<>'{}'"))
            print('Inline traces', len(traces), 'retained with inline fields', len(retained))
        else:
            retained = {}
    for _ in range(2):
        store = Store(path)
        with closing(store.conn) as conn:
            store.init_schema()
            assert not conn.execute('SELECT key FROM settings WHERE key IN (?,?,?)', keys).fetchall()
            assert set(radio_provenance.ids(conn)) == origins
            assert conn.execute('SELECT count(policy_kind) FROM rec_served_impressions').fetchone()[0] == count
            for identity, raw in traces.items():
                row = conn.execute('SELECT * FROM rec_served_impressions WHERE id=?', (identity,)).fetchone()
                assert served_facts.diagnostic(conn, row) == json.loads(raw)
            for identity, raw in retained.items():
                row = conn.execute('SELECT * FROM rec_served_impressions WHERE id=?', (identity,)).fetchone()
                diagnostic = served_facts.diagnostic(conn, row)
                assert all(diagnostic.get(key) == value for key, value in json.loads(raw).items())
            assert [(r[0], json.dumps(value) if (value := RECIPES.read(conn, f'draft:{r[0]}')) is not None else None)
                    for r in conn.execute('SELECT id FROM road_trip_recipes ORDER BY id')] == [
                        (identity, json.dumps(json.loads(raw)) if raw is not None else None) for identity, raw in drafts]
            assert [(r[0], r[1], PROVIDERS.read(conn, f'description:{r[0]}'), r[2]) for r in conn.execute(
                'SELECT id,status,units FROM album_description_requests ORDER BY id')] == [
                    (identity, status, json.loads(raw) if raw is not None else None, units)
                    for identity, status, raw, units in paid]
            if keys[1] in old:
                expected = json.loads(old[keys[1]])
                expected.pop('evidence', None)
                if expected.get('config'):
                    expected['config'] = expected['config'][:4]
                assert json.loads(store.settings.get_setting('rec_preparation_full')) == expected
            if keys[2] in old:
                expected = json.loads(old[keys[2]])
                expected.pop('updated_at', None)
                if expected.pop('suspended_by_vibe', False):
                    expected['held_by_vibe'] = True
                assert store.rec_proposals.get_proposals(keys[2]) == expected
            assert not conn.execute('PRAGMA foreign_key_check').fetchall()
            print('Schema', version, conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0],
                  'impressions', count, 'radio IDs', len(origins), 'recipes', len(drafts),
                  'requests and usage', len(paid), 'converted keys', sorted(old))
