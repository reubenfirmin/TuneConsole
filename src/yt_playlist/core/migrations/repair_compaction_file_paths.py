"""Repair historical compaction staging paths and clear unrecoverable dangling references."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

from ..schema_contract import MigrationError
from yt_playlist.core.sqlite_lifecycle import database_path

NAME = 'repair_compaction_file_paths'

_COMPACTION_DOMAIN_RE = re.compile(
    r'^(.*)/(?:\.([^/]+)\.compaction-[^/]+|tuneconsole-compact-[^/]+)/(?:copy|candidate|original)\.db\.([^/]+)/(.+)$'
)
_COMPACTION_SAMPLES_RE = re.compile(
    r'^(.*)/(?:\.([^/]+)\.compaction-[^/]+|tuneconsole-compact-[^/]+)/sample-attributes/(.+)$'
)

_TOUCHED_TABLES = (
    'artists',
    'playlist_scopes',
    'radio_sessions',
    'actions',
    'action_steps',
    'road_trip_recipes',
    'album_description_requests',
    'sample_attributes',
    'collection_file_writes',
    'enrichment_provider_config',
    'settings',
)


def _match_compaction_path(raw, db_raw):
    if not isinstance(raw, str):
        return None
    match = _COMPACTION_DOMAIN_RE.match(raw)
    if match:
        parent, orig_db, domain, rest = match.groups()
        if db_raw:
            db = Path(db_raw).resolve()
            return db.parent / f'{db.name}.{domain}' / rest
        base = orig_db or 'state.db'
        return Path(parent) / f'{base}.{domain}' / rest
    match = _COMPACTION_SAMPLES_RE.match(raw)
    if match:
        parent, _orig_db, rest = match.groups()
        if db_raw:
            db = Path(db_raw).resolve()
            return db.parent / 'sample-attributes' / rest
        return Path(parent) / 'sample-attributes' / rest
    return None


def _copy_if_present(source: Path, target: Path) -> None:
    if target.is_file() or not source.is_file():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='.repair-', dir=str(target.parent))
    os.close(fd)
    try:
        shutil.copy2(source, tmp_name)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _resolve_compaction_path(raw, db_raw):
    target = _match_compaction_path(raw, db_raw)
    if target is None:
        return None, True
    if not db_raw:
        return str(target), True
    _copy_if_present(Path(raw), target)
    return str(target), target.is_file()


def _rewrite_nested(value, db_raw, state):
    if isinstance(value, str):
        rewritten, present = _resolve_compaction_path(value, db_raw)
        if rewritten is not None:
            state['changed'] = True
            if not present:
                state['missing'] = True
            return rewritten
        return value
    if isinstance(value, list):
        return [_rewrite_nested(item, db_raw, state) for item in value]
    if isinstance(value, dict):
        return {k: _rewrite_nested(v, db_raw, state) for k, v in value.items()}
    return value


def _has_compaction_like(value):
    return isinstance(value, str) and ('.compaction-' in value or 'tuneconsole-compact-' in value)


@contextmanager
def coordinate_updates(conn, owners):
    """Relocate verified files while temporarily lifting historical UPDATE triggers."""
    if not conn.in_transaction:
        raise ValueError('Coordinate relocation requires a restore transaction')
    guards = []
    for owner in sorted(set(owners)):
        for name, sql in conn.execute(
                "SELECT name,sql FROM main.sqlite_schema WHERE type='trigger' AND tbl_name=?",
                (owner,)).fetchall():
            if 'UPDATE' in sql.upper().split(' ON ')[0]:
                guards.append(sql)
                conn.execute('DROP TRIGGER "' + name.replace('"', '""') + '"')
    try:
        yield
    finally:
        for sql in guards:
            conn.execute(sql)


def install(conn, _context):
    db_raw = database_path(conn)
    collection_changed = False

    with coordinate_updates(conn, _TOUCHED_TABLES):
        # 1. artists.discovery_recovery_filename
        for artist_id, raw in conn.execute(
            "SELECT id, discovery_recovery_filename FROM artists "
            "WHERE discovery_recovery_filename LIKE '%.compaction-%' "
            "OR discovery_recovery_filename LIKE '%tuneconsole-compact-%'"
        ).fetchall():
            rewritten, present = _resolve_compaction_path(raw, db_raw)
            if rewritten is None:
                continue
            collection_changed = True
            if present:
                conn.execute(
                    'UPDATE artists SET discovery_recovery_filename=? WHERE id=?',
                    (rewritten, artist_id),
                )
            else:
                conn.execute(
                    'UPDATE artists SET discovery_recovery_filename=NULL,'
                    'discovery_recovery_digest=NULL,discovery_recovery_bytes=NULL WHERE id=?',
                    (artist_id,),
                )

        # 2. playlist_scopes.recipe_recovery_filename
        for scope_id, raw in conn.execute(
            "SELECT id, recipe_recovery_filename FROM playlist_scopes "
            "WHERE recipe_recovery_filename LIKE '%.compaction-%' "
            "OR recipe_recovery_filename LIKE '%tuneconsole-compact-%'"
        ).fetchall():
            rewritten, present = _resolve_compaction_path(raw, db_raw)
            if rewritten is None:
                continue
            collection_changed = True
            if present:
                conn.execute(
                    'UPDATE playlist_scopes SET recipe_recovery_filename=? WHERE id=?',
                    (rewritten, scope_id),
                )
            else:
                conn.execute(
                    'UPDATE playlist_scopes SET recipe_id=NULL,recipe_revision=NULL,'
                    'recipe_created_at=NULL,recipe_recovery_filename=NULL,'
                    'recipe_recovery_digest=NULL,recipe_recovery_bytes=NULL,'
                    'recipe_media=NULL,recipe_model=NULL,recipe_journey=NULL,'
                    'recipe_opportunity_id=NULL,recipe_option_id=NULL,recipe_facets=NULL '
                    'WHERE id=?',
                    (scope_id,),
                )

        # 3. playlist_scopes.canvas_recovery_filename
        for scope_id, raw in conn.execute(
            "SELECT id, canvas_recovery_filename FROM playlist_scopes "
            "WHERE canvas_recovery_filename LIKE '%.compaction-%' "
            "OR canvas_recovery_filename LIKE '%tuneconsole-compact-%'"
        ).fetchall():
            rewritten, present = _resolve_compaction_path(raw, db_raw)
            if rewritten is None:
                continue
            collection_changed = True
            if present:
                conn.execute(
                    'UPDATE playlist_scopes SET canvas_recovery_filename=? WHERE id=?',
                    (rewritten, scope_id),
                )
            else:
                conn.execute(
                    'UPDATE playlist_scopes SET canvas_id=NULL,canvas_revision=NULL,'
                    'canvas_created_at=NULL,canvas_recovery_filename=NULL,'
                    'canvas_recovery_digest=NULL,canvas_recovery_bytes=NULL WHERE id=?',
                    (scope_id,),
                )

        # 4. radio_sessions.recovery_filename
        for session_id, raw in conn.execute(
            "SELECT id, recovery_filename FROM radio_sessions "
            "WHERE recovery_filename LIKE '%.compaction-%' "
            "OR recovery_filename LIKE '%tuneconsole-compact-%'"
        ).fetchall():
            rewritten, present = _resolve_compaction_path(raw, db_raw)
            if rewritten is None:
                continue
            collection_changed = True
            if present:
                conn.execute(
                    'UPDATE radio_sessions SET recovery_filename=? WHERE id=?',
                    (rewritten, session_id),
                )
            else:
                conn.execute('DELETE FROM radio_sessions WHERE id=?', (session_id,))

        # 5. actions.recovery_filename
        missing_action_ids = []
        for action_id, raw in conn.execute(
            "SELECT id, recovery_filename FROM actions "
            "WHERE recovery_filename LIKE '%.compaction-%' "
            "OR recovery_filename LIKE '%tuneconsole-compact-%'"
        ).fetchall():
            rewritten, present = _resolve_compaction_path(raw, db_raw)
            if rewritten is None:
                continue
            collection_changed = True
            if present:
                conn.execute(
                    'UPDATE actions SET recovery_filename=? WHERE id=?',
                    (rewritten, action_id),
                )
            else:
                missing_action_ids.append(action_id)

        if missing_action_ids:
            delete_guards = []
            for name, sql in conn.execute(
                "SELECT name, sql FROM main.sqlite_schema "
                "WHERE type='trigger' AND tbl_name IN ('actions', 'action_steps', 'action_targets')"
            ).fetchall():
                if 'BEFORE DELETE' in sql.upper().split(' ON ')[0]:
                    delete_guards.append(sql)
                    conn.execute('DROP TRIGGER "' + name.replace('"', '""') + '"')
            try:
                for action_id in missing_action_ids:
                    conn.execute('UPDATE actions SET undo_of_action_id=NULL WHERE undo_of_action_id=?', (action_id,))
                    conn.execute('DELETE FROM action_steps WHERE action_id=?', (action_id,))
                    conn.execute('DELETE FROM action_targets WHERE action_id=?', (action_id,))
                    conn.execute('DELETE FROM actions WHERE id=?', (action_id,))
            finally:
                for sql in delete_guards:
                    conn.execute(sql)

        # 6. Direct path columns on remaining tables
        for table, pk, col in (
            ('action_steps', 'id', 'recovery_filename'),
            ('action_steps', 'id', 'backup_filename'),
            ('road_trip_recipes', 'id', 'recovery_filename'),
            ('album_description_requests', 'id', 'evidence_filename'),
            ('sample_attributes', 'id', 'filename'),
            ('collection_file_writes', 'id', 'chunk_filename'),
        ):
            for row_id, raw in conn.execute(
                f"SELECT {pk}, {col} FROM {table} "
                f"WHERE {col} LIKE '%.compaction-%' OR {col} LIKE '%tuneconsole-compact-%'"
            ).fetchall():
                rewritten, _present = _resolve_compaction_path(raw, db_raw)
                if rewritten is not None:
                    collection_changed = True
                    conn.execute(f'UPDATE {table} SET {col}=? WHERE {pk}=?', (rewritten, row_id))

        for row_id, raw in conn.execute(
            "SELECT id, owner_id FROM collection_file_writes "
            "WHERE kind='prepared-display' "
            "AND (owner_id LIKE '%.compaction-%' OR owner_id LIKE '%tuneconsole-compact-%')"
        ).fetchall():
            rewritten, _present = _resolve_compaction_path(raw, db_raw)
            if rewritten is not None:
                collection_changed = True
                conn.execute('UPDATE collection_file_writes SET owner_id=? WHERE id=?', (rewritten, row_id))

        # 7. JSON columns inside tables
        for table, pk, col in (
            ('actions', 'id', 'backup_inventory'),
            ('collection_file_writes', 'id', 'display_manifest'),
            ('enrichment_provider_config', 'provider', 'description_access'),
        ):
            for row_id, raw in conn.execute(
                f"SELECT {pk}, {col} FROM {table} "
                f"WHERE {col} LIKE '%.compaction-%' OR {col} LIKE '%tuneconsole-compact-%'"
            ).fetchall():
                try:
                    parsed = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                state = {'changed': False, 'missing': False}
                updated = _rewrite_nested(parsed, db_raw, state)
                if state['changed']:
                    collection_changed = True
                    conn.execute(
                        f'UPDATE {table} SET {col}=? WHERE {pk}=?',
                        (json.dumps(updated, separators=(',', ':')), row_id),
                    )

        # 8. settings.value
        for key, raw in conn.execute(
            "SELECT key, value FROM settings "
            "WHERE value LIKE '%.compaction-%' OR value LIKE '%tuneconsole-compact-%'"
        ).fetchall():
            try:
                parsed = json.loads(raw)
            except (TypeError, ValueError):
                rewritten, present = _resolve_compaction_path(raw, db_raw)
                if rewritten is not None:
                    if not present and key in ('rec_autotune_reference', 'radio_seed_reference'):
                        conn.execute('DELETE FROM settings WHERE key=?', (key,))
                    else:
                        conn.execute('UPDATE settings SET value=? WHERE key=?', (rewritten, key))
                continue
            state = {'changed': False, 'missing': False}
            updated = _rewrite_nested(parsed, db_raw, state)
            if state['changed']:
                collection_changed = True
                if state['missing'] and key in ('rec_autotune_reference', 'radio_seed_reference'):
                    conn.execute('DELETE FROM settings WHERE key=?', (key,))
                else:
                    conn.execute(
                        'UPDATE settings SET value=? WHERE key=?',
                        (json.dumps(updated, separators=(',', ':')), key),
                    )

        if collection_changed:
            conn.execute('UPDATE collection_file_writes SET ownership_revision=ownership_revision+1 WHERE id=0')


def validate(conn):
    checks = (
        ('artists', 'discovery_recovery_filename'),
        ('playlist_scopes', 'recipe_recovery_filename'),
        ('playlist_scopes', 'canvas_recovery_filename'),
        ('radio_sessions', 'recovery_filename'),
        ('actions', 'recovery_filename'),
        ('actions', 'backup_inventory'),
        ('action_steps', 'recovery_filename'),
        ('action_steps', 'backup_filename'),
        ('road_trip_recipes', 'recovery_filename'),
        ('album_description_requests', 'evidence_filename'),
        ('sample_attributes', 'filename'),
        ('collection_file_writes', 'chunk_filename'),
        ('collection_file_writes', 'display_manifest'),
        ('enrichment_provider_config', 'description_access'),
        ('settings', 'value'),
    )
    for table, col in checks:
        if col not in {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}:
            # Later file cutovers remove the superseded SQL body entirely.
            continue
        for (value,) in conn.execute(
            f"SELECT {col} FROM {table} "
            f"WHERE {col} LIKE '%.compaction-%' OR {col} LIKE '%tuneconsole-compact-%'"
        ).fetchall():
            if _match_compaction_path(value, '') is not None or (
                _has_compaction_like(value) and (
                    '/copy.db.' in value or '/candidate.db.' in value
                    or '/original.db.' in value or '/sample-attributes/' in value
                )
            ):
                raise MigrationError(f'Stale compaction path remains in {table}.{col}')
