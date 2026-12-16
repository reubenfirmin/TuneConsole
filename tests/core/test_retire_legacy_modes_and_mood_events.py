"""Verify Change 299 migrates mood_events onto player_events and retires legacy taste modes."""
from contextlib import closing
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.genre_catalog_support import bound_catalog
from yt_playlist.composition.store import Store
from yt_playlist.core import destination_schema
from yt_playlist.core.migrations import migrate, regular, schema_bootstrap
from yt_playlist.core.migrations.runner import Context


def _prepare_pre_299_database(conn):
    conn.execute('BEGIN IMMEDIATE')
    schema_bootstrap.install_release(conn, 1.)
    conn.commit()
    # Apply every post-release change up through 298, stopping right before 299.
    boundary = destination_schema.RELEASE_CHANGE
    pre_299 = [c for c in regular.CHANGES[boundary:] if c.version < 299]
    for change in pre_299:
        retire = change.name in (
            'retire_metadata_evidence',
            'remove_vibe_version_catalog',
            'simplify_recommendation_publication',
        )
        if retire:
            conn.execute('PRAGMA foreign_keys=OFF')
        conn.execute('BEGIN IMMEDIATE')
        change.apply(conn, Context(100.0, None))
        change.validate(conn)
        conn.execute('INSERT INTO schema_changes VALUES (?,?,?)', (change.version, change.name, 100.0))
        conn.commit()
        if retire:
            conn.execute('PRAGMA foreign_keys=ON')


def test_change_299_migrates_mood_events_and_retires_legacy_mode_storage(tmp_path, monkeypatch):
    bound_catalog(monkeypatch)
    db_path = tmp_path / 'pre-299.db'
    store = Store(db_path)
    with closing(store.conn) as conn:
        _prepare_pre_299_database(conn)

        # Seed a recording, mood_events, legacy & live taste_groups, playlist mode pick, and retired settings.
        with conn:
            rec_id = conn.execute(
                "INSERT INTO recordings(identity_key,title,artist,created_at) VALUES ('song a|artist','Song A','Artist',1)"
            ).lastrowid
            rec_b = conn.execute(
                "INSERT INTO recordings(identity_key,title,artist,created_at) VALUES ('song b|artist','Song B','Artist',1)"
            ).lastrowid
            conn.execute(
                "INSERT INTO mood_events(created_at,direction,seeds) VALUES (1000.0, 1, ?)",
                (json.dumps([{'position': 0, 'recording_id': rec_id,
                              'unresolved_key': None, 'reason': None}]),),
            )
            conn.execute(
                "INSERT INTO mood_events(created_at,direction,seeds) VALUES (1010.0, -1, ?)",
                (json.dumps([{'position': 0, 'recording_id': rec_b,
                              'unresolved_key': None, 'reason': None}]),),
            )
            # Legacy-only mode row (no current_definition, no members).
            conn.execute(
                "INSERT INTO taste_groups(external_key,legacy_mode_id,created_at,mode_label,mode_families,"
                "mode_centroid,mode_size,mode_rep_keys,mode_first_seen,mode_last_seen,mode_space,mode_active) "
                "VALUES ('legacy:7',7,50.0,'House','[]',X'0000803f',1,'[]',50.0,50.0,'s1',1)"
            )
            # Live taste group with definition and member.
            live_gid = conn.execute(
                "INSERT INTO taste_groups(external_key,created_at,current_definition) "
                "VALUES ('group-live',60.0,'{\"name\":\"Late Night\"}')"
            ).lastrowid
            conn.execute(
                "INSERT INTO group_members(recording_id,group_id) VALUES (?,?)",
                (rec_id, live_gid),
            )
            # Playlist with legacy mode pick columns populated.
            playlist_id = conn.execute(
                "INSERT INTO playlists(title,is_current,picked_mode_id,picked_ranker,mode_picked_at) "
                "VALUES ('Saved Mix',1,7,'ppr',120.0)"
            ).lastrowid
            # Retired settings + one retained setting.
            conn.executemany(
                'INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)',
                (
                    ('taste_mode_offers:1', '{"wheelhouse":[7,null,null,100]}'),
                    ('rec_autotune_reference', '{"filename":"old.json"}'),
                    ('rec_param:modes_k', '14'),
                    ('rec_param:modes_min_members', '40'),
                    ('rec_param:modes_match_threshold', '0.6'),
                    ('choice_learned:choice_bandit', '{"id":1,"built_at":1,"document":{}}'),
                    ('retained-setting', 'keep-me'),
                ),
            )

        # Apply Change 299 via full startup init_schema().
        store.init_schema()

        # 1. mood_events migrated cleanly into player_events and dropped.
        objects = {row[0] for row in conn.execute('SELECT name FROM sqlite_schema')}
        for dropped in (
            'mood_events', 'ix_mood_event_order', 'legacy_mode_payloads', 'taste_mode_offers',
            'ix_mode_pick_mode_time', 'allocated_taste_mode_delete', 'allocated_taste_mode_insert',
            'allocated_taste_mode_update', 'monotonic_taste_mode_allocation',
            'complete_taste_mode_reactivation', 'published_taste_mode_reactivation',
            'playlist_legacy_mode_pick_insert', 'playlist_legacy_mode_pick_update',
        ):
            assert dropped not in objects

        recent = store.rec_signals.recent_mood_events(limit=10)
        assert recent == [
            (1010.0, -1, ['song b|artist']),
            (1000.0, 1, ['song a|artist']),
        ]
        # The relational reference still retains a recording used by a mood event.
        with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY'):
            with conn:
                conn.execute('DELETE FROM recordings WHERE id=?', (rec_b,))

        # 2. playlists dropped legacy mode columns while preserving the playlist row.
        playlist_cols = {row[1] for row in conn.execute('PRAGMA table_info(playlists)')}
        assert {'picked_mode_id', 'picked_ranker', 'mode_picked_at'}.isdisjoint(playlist_cols)
        assert conn.execute('SELECT title FROM playlists WHERE id=?', (playlist_id,)).fetchone()[0] == 'Saved Mix'

        # 3. taste_groups dropped legacy columns, kept live group & member, pruned legacy-only row.
        group_cols = {row[1] for row in conn.execute('PRAGMA table_info(taste_groups)')}
        assert group_cols == {'id', 'external_key', 'created_at', 'name', 'display'}
        groups = conn.execute('SELECT id, external_key, name FROM taste_groups').fetchall()
        assert [(g[0], g[1], g[2]) for g in groups] == [(live_gid, 'group-live', 'Late Night')]
        assert conn.execute('SELECT group_id FROM group_members WHERE recording_id=?', (rec_id,)).fetchone()[0] == live_gid

        # 4. Retired settings cleaned, unrelated settings preserved.
        for key in (
            'taste_mode_maintenance', 'taste_mode_high_water', 'taste_mode_offers:1',
            'rec_autotune_reference', 'rec_param:modes_k', 'rec_param:modes_min_members',
            'rec_param:modes_match_threshold', 'choice_learned:choice_bandit',
        ):
            assert conn.execute('SELECT 1 FROM settings WHERE key=?', (key,)).fetchone() is None
        assert store.settings.get_setting('retained-setting') == 'keep-me'

        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'

    # 5. Reopening the migrated database validates cleanly.
    reopened = Store(db_path)
    with closing(reopened.conn):
        reopened.init_schema()
        assert len(reopened.rec_signals.recent_mood_events(limit=10)) == 2
