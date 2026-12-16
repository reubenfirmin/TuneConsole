"""Populated migration and runtime checks for #2089 discovery exposure/fetch cutover."""
from contextlib import closing
import json
import shutil
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import discovery_exposure_cutover, migrate, regular, schema_bootstrap
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import discovery_checkpoints, discovery_provenance


@pytest.fixture(scope='module')
def pre_2089_db(tmp_path_factory):
    path = tmp_path_factory.mktemp('pre-2089') / 'state.db'
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            conn.execute('BEGIN')
            schema_bootstrap.install_release(conn, 1.0)
        boundary = next(
            i for i, change in enumerate(regular.CHANGES)
            if change.name == discovery_exposure_cutover.NAME
        )
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn, clock=lambda: 1.0)
    return path


def test_populated_discovery_views_and_fetch_sources_migrate_and_reopen(tmp_path, pre_2089_db):
    path = tmp_path / 'state.db'
    shutil.copyfile(pre_2089_db, path)

    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            rec_shown = conn.execute(
                "INSERT INTO recordings(identity_key,title,artist,provisional) VALUES ('shown|a','Shown','A',0)"
            ).lastrowid
            entry_id = conn.execute(
                "INSERT INTO track_sources(recording_id,video_id,title,artist,source_type) "
                "VALUES (?,'vid-shown','Shown','A','youtube')",
                (rec_shown,),
            ).lastrowid
            conn.execute(
                'UPDATE recordings SET discovery_entry_id=?,discovery_found_at=10,discovery_views=? WHERE id=?',
                (entry_id, json.dumps({'view-1': 100.0, 'play:99': 150.0, 'view-2': 200.0}), rec_shown),
            )
            rec_retired = conn.execute(
                "INSERT INTO recordings(identity_key,title,artist,provisional,discovery_views) "
                "VALUES ('retired|a','Retired','A',0,?)",
                (json.dumps({'old-view': 50.0}),),
            ).lastrowid

            art_shown = conn.execute(
                "INSERT INTO artists(name,provisional,discovery_candidate,discovery_found_at,discovery_views) "
                "VALUES ('Artist One',0,1,20,?)",
                (json.dumps({'artist-view-a': 300.0}),),
            ).lastrowid

            alb_shown = conn.execute(
                "INSERT INTO albums(title,artist,metadata_rank,discovery_found_at,discovery_views) "
                "VALUES ('Album One','Artist One',1,30,?)",
                (json.dumps({'album-v1': 400.0, 'album-v2': 450.0}),),
            ).lastrowid
            conn.execute(
                "INSERT INTO album_provider_ids(album_id,provider,provider_id,is_primary) "
                "VALUES (?,'youtube','MPREb_one',1)",
                (alb_shown,),
            )

            origin_id = conn.execute(
                "INSERT INTO discovery_origins(kind,album_id,resolution_status,fetch_sources) "
                "VALUES ('album',?,'resolved',?)",
                (alb_shown, json.dumps([['album', 'MPREb_one'], ['album', 'MPREb_alias']])),
            ).lastrowid

    store = Store(path)
    with closing(store.conn) as conn:
        store.init_schema()

        for table in ('recordings', 'artists', 'albums'):
            assert 'discovery_views' not in {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
        assert 'fetch_sources' not in {row[1] for row in conn.execute('PRAGMA table_info(discovery_origins)')}
        assert [r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")] == []

        assert tuple(conn.execute(
            'SELECT discovery_offered_count,discovery_first_shown,discovery_last_shown FROM recordings WHERE id=?',
            (rec_shown,),
        ).fetchone()) == (2, 100.0, 200.0)
        assert discovery_provenance.offer_views(conn, 'track', rec_retired) == {'old-view': 50.0}
        assert tuple(conn.execute(
            'SELECT offered_count,first_shown,last_shown FROM discovered_artists WHERE artist_id=?',
            (art_shown,),
        ).fetchone()) == (1, 300.0, 300.0)
        assert tuple(conn.execute(
            'SELECT offered_count,first_shown,last_shown FROM discovered_albums WHERE browse_id=?',
            ('MPREb_one',),
        ).fetchone()) == (2, 400.0, 450.0)
        assert discovery_checkpoints.fetched(conn, ['MPREb_one', 'MPREb_alias', 'MPREb_missing']) == {
            'MPREb_one',
            'MPREb_alias',
        }
        assert list(map(tuple, conn.execute(
            'SELECT origin_id,source_kind,source_identifier FROM discovery_origin_fetches ORDER BY source_identifier'
        ))) == [
            (origin_id, 'album', 'MPREb_alias'),
            (origin_id, 'album', 'MPREb_one'),
        ]

    reopened = Store.open_current(path)
    with closing(reopened.conn):
        assert reopened.discovery.record_discovery_impressions('album', ['MPREb_one'], 'album-v2', 999.0) == 0
        assert reopened.discovery.record_discovery_impressions('album', ['MPREb_one'], 'album-v3', 500.0) == 1
        assert reopened.discovery.get_discovered_albums()[0]['offered_count'] == 3
        reopened.discovery.repository.remember_source_tokens(['radio:vid-shown'])
        assert discovery_checkpoints.fetched(reopened.conn, ['radio:vid-shown']) == {'radio:vid-shown'}


def test_malformed_discovery_views_rolls_back_migration(tmp_path, pre_2089_db):
    path = tmp_path / 'bad.db'
    shutil.copyfile(pre_2089_db, path)
    store = Store(path)
    with closing(store.conn):
        with store.conn:
            store.conn.execute(
                "INSERT INTO artists(name,provisional,discovery_views) VALUES ('Bad',0,?)",
                (json.dumps({'bad-view': 'not-a-timestamp'}),),
            )
        with pytest.raises(MigrationError, match='Invalid stored artists discovery impression entry'):
            store.init_schema()
    with closing(sqlite3.connect(path)) as check_conn:
        assert 'discovery_views' in {row[1] for row in check_conn.execute('PRAGMA table_info(artists)')}
