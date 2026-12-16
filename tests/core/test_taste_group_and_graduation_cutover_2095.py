"""Populated migration, rollback, Library-scope, and runtime checks for #2095."""
from contextlib import closing
import json
import shutil
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import (
    migrate,
    regular,
    schema_bootstrap,
    taste_group_and_graduation_cutover,
)
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import live_group_queries, taste_axes
from yt_playlist.repos.state_document_files import PREPARATION


@pytest.fixture(scope='module')
def pre_2095_db(tmp_path_factory):
    path = tmp_path_factory.mktemp('pre-2095') / 'state.db'
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            conn.execute('BEGIN')
            schema_bootstrap.install_release(conn, 1.0)
        boundary = next(
            i for i, change in enumerate(regular.CHANGES)
            if change.name == taste_group_and_graduation_cutover.NAME
        )
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn, clock=lambda: 1.0)
    return path


def test_populated_groups_and_graduations_migrate_preserve_library_scope_and_reopen(tmp_path, pre_2095_db):
    path = tmp_path / 'state.db'
    shutil.copyfile(pre_2095_db, path)

    definition_one = {
        'name': 'Driving techno',
        'base': 'techno',
        'subtitle': 'Ritchie Hawtin, Jeff Mills',
        'display': True,
        'naming_policy': 'supported-contrasting-names-5',
        'traits': [['relaxed', 'Driving']],
        'medians': {'relaxed': 0.18, 'groove': 0.84},
        'genres': [['Techno', 12], ['Minimal Techno', 4]],
        'families': [['electronic', 16]],
        'rep_keys': ['lib-song|artist'],
    }

    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            conn.execute("INSERT OR IGNORE INTO genre_family(key,name) VALUES ('electronic','Electronic')")
            conn.execute(
                "INSERT OR IGNORE INTO genre_catalog(key,name,family_key,source) "
                "VALUES ('techno','Techno','electronic','catalog')"
            )
            axis_genre = conn.execute(
                "INSERT INTO taste_axes(kind,genre_key,graduation_history) VALUES ('genre','techno',?)",
                (json.dumps([
                    [1, 'like', 1.25, 1.08, 1.08, 100.5],
                    [3, 'theme', 2.0, 1.12, 1.2096, 300.0],
                ]),),
            ).lastrowid
            axis_other = conn.execute(
                "INSERT INTO taste_axes(kind,value,graduation_history) VALUES ('other','group:ext-one',?)",
                (json.dumps([[2, 'dated-support', -1.5, 0.92, 0.92, 200.0]]),),
            ).lastrowid
            conn.execute(
                "INSERT OR REPLACE INTO settings(key,value) VALUES (?, '3')",
                (taste_axes.GRADUATION_SERIAL,),
            )

            rec_lib = conn.execute(
                "INSERT INTO recordings(identity_key,title,artist,provisional,has_saved_source,effective_genre_key) "
                "VALUES ('lib-song|artist','Lib Song','Artist',0,1,'techno')"
            ).lastrowid
            rec_non_lib = conn.execute(
                "INSERT INTO recordings(identity_key,title,artist,provisional,has_saved_source) "
                "VALUES ('catalog-only|artist','Catalog Only','Artist',0,0)"
            ).lastrowid

            gid = conn.execute(
                "INSERT INTO taste_groups(external_key,created_at,current_definition) VALUES ('ext-one',10.0,?)",
                (json.dumps(definition_one),),
            ).lastrowid
            retired_gid = conn.execute(
                "INSERT INTO taste_groups(external_key,created_at,current_definition) VALUES ('ext-retired',5.0,NULL)"
            ).lastrowid
            conn.executemany(
                'INSERT INTO group_members(recording_id,group_id) VALUES (?,?)',
                [(rec_lib, gid), (rec_non_lib, gid)],
            )
            conn.execute(
                "INSERT INTO rec_feedback(surface,item_key,kind,created_at,recording_id) "
                "VALUES ('for_you','lib-song|artist','like',50.0,?)",
                (rec_lib,),
            )
            conn.execute(
                "INSERT INTO rec_feedback(surface,item_key,kind,created_at,recording_id) "
                "VALUES ('for_you','catalog-only|artist','like',50.0,?)",
                (rec_non_lib,),
            )

    store = Store(path)
    with closing(store.conn) as conn:
        store.init_schema()

        assert 'graduation_history' not in {r[1] for r in conn.execute('PRAGMA table_info(taste_axes)')}
        assert 'current_definition' not in {r[1] for r in conn.execute('PRAGMA table_info(taste_groups)')}
        assert conn.execute(
            "SELECT type FROM sqlite_schema WHERE name='taste_axis_graduations'"
        ).fetchone()[0] == 'table'
        assert conn.execute(
            'SELECT 1 FROM settings WHERE key=?', (taste_axes.GRADUATION_SERIAL,)
        ).fetchone() is None
        assert [r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")] == []

        # Shared Library scope excludes non-Library recordings from group size and liked_landscape.
        defs = live_group_queries.definitions(conn)
        assert len(defs) == 1
        assert defs[0] == {
            **definition_one,
            'id': gid,
            'group_id': 'ext-one',
            'size': 1,
        }
        assert PREPARATION.read(conn, 'group_descriptions') == {
            'ext-one': {k: definition_one[k] for k in live_group_queries.EXTRA_FIELDS if k in definition_one}
        }
        assert tuple(conn.execute('SELECT name,display FROM taste_groups WHERE id=?', (retired_gid,)).fetchone()) == (
            None,
            None,
        )
        landscape = store.listening_analytics.liked_landscape(100.0)
        assert ('techno', gid, 'Driving techno', 1) in landscape
        assert (None, None, None, 1) in landscape
        from yt_playlist.repos.music_api import MusicAPIRepo

        api_repo = MusicAPIRepo(store)
        assert api_repo.metadata(rec_lib)['groups'] == [
            {'group_id': gid, 'external_key': 'ext-one', 'name': 'Driving techno'}
        ]
        assert api_repo.metadata(rec_non_lib)['groups'] == []

        # Graduation queries preserve exact IDs, tokens, filters, ordering, and counts.
        recent = [dict(r) for r in store.rec_signals.recent_graduations()]
        assert [r['id'] for r in recent] == [3, 2, 1]
        assert [r['axis'] for r in recent] == ['genre:techno', 'group:ext-one', 'genre:techno']
        assert store.rec_signals.graduation_log_counts() == {'like': 1, 'theme': 1, 'dated-support': 1}
        assert [tuple(r) for r in store.rec_signals.graduation_audit_rows()] == [
            ('genre:techno', 'like', pytest.approx(1.08)),
            ('group:ext-one', 'dated-support', pytest.approx(0.92)),
            ('genre:techno', 'theme', pytest.approx(1.12)),
        ]
        assert axis_genre != axis_other

    reopened = Store.open_current(path)
    with closing(reopened.conn):
        reopened.rec_signals.log_graduation('genre:techno', 'play', 1.1, 1.04, 1.258, 400.0)
        latest = dict(reopened.rec_signals.recent_graduations(limit=1)[0])
        assert latest['id'] == 4 and latest['source'] == 'play'
        with reopened.conn:
            live_group_queries.refresh_definitions(
                reopened.conn,
                {gid: {**definition_one, 'name': 'Minimal driving techno', 'display': False}},
            )
        refreshed = live_group_queries.definitions(reopened.conn)[0]
        assert refreshed['name'] == 'Minimal driving techno'
        assert refreshed['display'] is False
        assert refreshed['rep_keys'] == ['lib-song|artist']


def test_malformed_graduation_history_rolls_back_migration(tmp_path, pre_2095_db):
    path = tmp_path / 'bad-2095.db'
    shutil.copyfile(pre_2095_db, path)
    store = Store(path)
    with closing(store.conn):
        with store.conn:
            store.conn.execute(
                "INSERT INTO taste_axes(kind,value,graduation_history) VALUES ('other','custom-axis',?)",
                (json.dumps([['bad-tuple']]),),
            )
        with pytest.raises(MigrationError, match='Invalid stored taste-axis graduation tuple'):
            store.init_schema()
    with closing(sqlite3.connect(path)) as check_conn:
        assert 'graduation_history' in {r[1] for r in check_conn.execute('PRAGMA table_info(taste_axes)')}
