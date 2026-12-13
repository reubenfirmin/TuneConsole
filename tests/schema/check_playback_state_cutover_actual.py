"""Verify actual-library On Air launch tokens, seed reference, mirror documents and TV continuations upgrade."""
from contextlib import closing
import json

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, playback_state_cutover as change, regular
from yt_playlist.repos import recommendation_output_records, tv_continuations
from yt_playlist.repos.state_document_files import PLAYBACK


def test_installed_playback_state_migrates_and_reopens(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    store = Store(path)
    boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == change.NAME)
    with closing(store.conn) as conn:
        with monkeypatch.context() as prior:
            prior.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn, prepare_change=lambda name, now: store._application.prepare_migration(store, name, now))

        launches_before = dict(
            conn.execute('SELECT launch.value,s.id FROM radio_sessions s,json_each(s.launch_ids) launch')
        )
        assert launches_before, 'Actual library must exercise populated Radio launch tokens'
        baselines_before = {
            pid: json.loads(raw)
            for pid, raw in conn.execute('SELECT id,mirror_baseline FROM playlists WHERE mirror_baseline IS NOT NULL')
        }
        attempts_before = {
            pid: json.loads(raw)
            for pid, raw in conn.execute('SELECT id,mirror_attempt FROM playlists WHERE mirror_attempt IS NOT NULL')
        }
        assert baselines_before, 'Actual library must exercise populated playlist mirror baselines'
        dirty_before = [
            row[0]
            for row in conn.execute('''
                SELECT p.id FROM playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id
                WHERE p.is_current=1 AND p.id>0 AND
                  (s.kind='app' OR (s.kind='shared' AND p.account_id IS NOT NULL
                   AND s.provider_playlist_id NOT IN ('LM','SE')))
                  AND (s.provider_playlist_id IS NULL OR p.mirror_attempt IS NOT NULL
                       OR p.mirror_baseline IS NULL
                       OR json_extract(p.mirror_baseline,'$.local_revision') IS NOT p.local_revision)
                ORDER BY p.id
            ''')
        ]
        seed_raw = conn.execute("SELECT value FROM settings WHERE key='radio_seed_reference'").fetchone()
        seed_before = json.loads(seed_raw[0]) if seed_raw and seed_raw[0] else None
        triggers_before = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]

        with monkeypatch.context() as cutover:
            cutover.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])
            store.init_schema()
            triggers_after = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
            assert triggers_after == triggers_before - 4
            assert not conn.execute(
                "SELECT 1 FROM settings WHERE key IN ('radio_seed_reference','choice_playback_pending','tv_unresolved_continuations')"
            ).fetchone()
            assert not conn.execute('PRAGMA foreign_key_check').fetchall()

        store.init_schema()
        store._bind_repositories()
        assert store.radio_checkpoints.launch_receipts() == launches_before

        baselines_after = {
            pid: PLAYBACK.read(conn, f'mirror-baseline:{pid}')
            for pid, in conn.execute('SELECT id FROM playlists WHERE mirror_baseline_revision IS NOT NULL')
        }
        attempts_after = {
            pid: PLAYBACK.read(conn, f'mirror-attempt:{pid}')
            for pid, in conn.execute('SELECT id FROM playlists WHERE mirror_attempt_active=1')
        }
        assert baselines_after == baselines_before
        assert attempts_after == attempts_before
        dirty_after = store.youtube.mirror_batch(after=0, limit=100000, dirty_only=True)
        assert dirty_after == dirty_before
        assert recommendation_output_records.saved_reference(
            conn, recommendation_output_records.RADIO_SEED_OWNER
        ) == seed_before
        assert not conn.execute(
            "SELECT 1 FROM settings WHERE key IN ('radio_seed_reference','choice_playback_pending','tv_unresolved_continuations')"
        ).fetchone()
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()

        report.update(
            launches_compared=len(launches_before),
            baselines_compared=len(baselines_before),
            attempts_compared=len(attempts_before),
            dirty_playlists_compared=len(dirty_before),
            has_seed_reference=seed_before is not None,
            tv_continuations_count=len(list(tv_continuations.read_all(conn))),
            triggers_before=triggers_before,
            triggers_after=triggers_after,
        )

    reopened = Store(path)
    with closing(reopened.conn) as conn:
        reopened.init_schema()
        assert reopened.radio_checkpoints.launch_receipts() == launches_before
        assert reopened.youtube.mirror_batch(after=0, limit=100000, dirty_only=True) == dirty_before
        report['schema_changes'] = conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0]
    report_file('playback-state-cutover.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, sort_keys=True))
