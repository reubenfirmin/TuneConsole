"""Migration C296 tests for #2261: repair stale compaction paths and heal dangling references."""
import hashlib
import json
from pathlib import Path
import shutil
import uuid

from yt_playlist.core import collection_files, fao
from yt_playlist.core.migrations import collection_file_layout, repair_compaction_file_paths, migrate, regular, schema_bootstrap
from yt_playlist.composition.store import Store


def _write_collection_recovery(col_root: Path, kind: str, owner: object, payload: object) -> tuple[str, str, int]:
    raw = collection_files.encode(kind, owner, payload)
    digest = hashlib.sha256(raw).hexdigest()
    path = col_root / digest[:2] / f'{digest}.json'
    fao.write(path, raw)
    return str(path), digest, len(raw)


def _write_raw(rec_root: Path, payload: object) -> tuple[str, str, int]:
    raw = json.dumps(payload, separators=(',', ':')).encode('utf-8')
    digest = hashlib.sha256(raw).hexdigest()
    path = rec_root / digest[:2] / f'{digest}.json'
    fao.write(path, raw)
    return str(path), digest, len(raw)


def _seed_stale_compaction_rows(store: Store, *, delete_staging_before_migration: bool):
    db = Path(store._db_path).resolve()
    staging = db.parent / f'.{db.name}.compaction-4f10731abdd44d31865ed78a4b60dc95'
    col_root = staging / 'copy.db.collections'
    rec_root = staging / 'copy.db.recommendations'

    # 1. Discovery artist with stale compaction explanation path.
    artist_id = store.artists.ensure_artist('Sigur Rós')
    a_file, a_digest, a_bytes = _write_collection_recovery(
        col_root, 'discovery-candidate', artist_id,
        {'because': ['Ambient'], 'fits': ['Relax']},
    )
    store.conn.execute(
        'UPDATE artists SET discovery_candidate=1, discovery_score=0.9, '
        'discovery_recovery_filename=?, discovery_recovery_digest=?, discovery_recovery_bytes=? '
        'WHERE id=?',
        (a_file, a_digest, a_bytes, artist_id),
    )

    # 2. Playlist scope with stale recipe + canvas compaction paths.
    r_file, r_digest, r_bytes = _write_collection_recovery(
        col_root, 'playlist-recipe', 101,
        {'model': 'v1', 'mode': 'focus'},
    )
    c_file, c_digest, c_bytes = _write_collection_recovery(
        col_root, 'playlist-canvas', 201,
        '{"nodes":[]}',
    )
    scope_id = 'scope-stale-1'
    store.conn.execute(
        "INSERT INTO playlist_scopes(id,provider_playlist_id,account_id,kind,"
        "recipe_id,recipe_revision,recipe_created_at,recipe_recovery_filename,recipe_recovery_digest,recipe_recovery_bytes,recipe_facets,"
        "canvas_id,canvas_revision,canvas_created_at,canvas_recovery_filename,canvas_recovery_digest,canvas_recovery_bytes) "
        "VALUES (?,'PL-STALE',NULL,'shared',101,?,100.0,?,?,?,'[]',201,?,100.0,?,?,?)",
        (scope_id, uuid.uuid4().hex, r_file, r_digest, r_bytes,
         uuid.uuid4().hex, c_file, c_digest, c_bytes),
    )

    # 3. Radio session with stale compaction recovery path.
    rs_file, rs_digest, rs_bytes = _write_collection_recovery(
        col_root, 'radio-session', 'rs-stale',
        {'episode_id': 'rs-stale', 'phase': 'playing', 'app_owned': True},
    )
    store.conn.execute(
        "INSERT INTO radio_sessions(id,account_id,playlist_scope_id,status,revision,"
        "recovery_filename,recovery_digest,recovery_bytes,updated_at) "
        "VALUES ('rs-stale',NULL,?,'playing',1,?,?,?,50.0)",
        (scope_id, rs_file, rs_digest, rs_bytes),
    )

    # 4. Planned action with stale compaction recovery path.
    act_id = 9001
    act_file, act_digest, act_bytes = _write_collection_recovery(
        col_root, 'action', act_id,
        {'params': '{}', 'plan': '{}', 'undo': None},
    )
    store.conn.execute(
        "INSERT INTO actions(id,kind,status,revision,idempotency_key,intent_digest,created_at,"
        "recovery_filename,recovery_digest,recovery_bytes) "
        "VALUES (?,'plan','planned',?,?,?,100.0,?,?,?)",
        (act_id, uuid.uuid4().hex, 'idem-stale-1', 'a' * 64, act_file, act_digest, act_bytes),
    )

    # 5. Setting rec_autotune_reference pointing to stale compaction recommendation file.
    at_file, at_digest, at_bytes = _write_raw(rec_root, {'weights': [1.0]})
    store.conn.execute(
        "INSERT OR REPLACE INTO settings(key, value) VALUES ('rec_autotune_reference', ?)",
        (json.dumps({'observed_at': 100.0, 'filename': at_file, 'digest': at_digest, 'bytes': at_bytes}),),
    )
    store.conn.commit()

    if delete_staging_before_migration:
        shutil.rmtree(staging)

    return {
        'staging': staging,
        'artist_id': artist_id,
        'scope_id': scope_id,
        'action_id': act_id,
    }


def _init_predecessor(store, monkeypatch):
    with store.conn.atomic():
        schema_bootstrap.install_release(store.conn, 1.)
    with monkeypatch.context() as prior:
        prior.setattr(regular, 'CHANGES', regular.CHANGES[:339])
        migrate(store.conn)
    store._bind_repositories()


def test_2261_migration_preserves_intact_compaction_files_and_rewrites_paths(tmp_path, monkeypatch):
    db_path = tmp_path / 'state.db'
    store = Store(db_path)
    try:
        _init_predecessor(store, monkeypatch)
        seeded = _seed_stale_compaction_rows(store, delete_staging_before_migration=False)

        store.conn.execute('BEGIN IMMEDIATE')
        repair_compaction_file_paths.install(store.conn, None)
        store.conn.commit()
        repair_compaction_file_paths.validate(store.conn)

        # Delete the old compaction staging dir just like #2229 does.
        shutil.rmtree(seeded['staging'])

        # Current readers receive numeric references after the later file
        # upgrade. It must be possible to convert using only the repaired paths.
        with store.conn.atomic():
            collection_file_layout.install(store.conn, None)
            collection_file_layout.validate(store.conn)
        discovered = store.discovery.get_discovered_artists()
        assert len(discovered) == 1
        assert discovered[0]['because'] == ['Ambient']
        assert discovered[0]['fits'] == ['Relax']
        assert store.playlist_recipes.get_recipe(seeded['scope_id'])['mode'] == 'focus'
        assert store.playlist_recipes.get_cluster_canvas(seeded['scope_id']) == '{"nodes":[]}'
        assert store.actions.get_action(seeded['action_id']) is not None
        ref = json.loads(store.conn.execute("SELECT value FROM settings WHERE key='rec_autotune_reference'").fetchone()[0])
        assert '.compaction-' not in ref['filename']
        assert Path(ref['filename']).is_file()
        assert store.conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert store.conn.execute('PRAGMA foreign_key_check').fetchall() == []
    finally:
        store.conn.close()


def test_2261_migration_heals_already_deleted_compaction_files_without_file_not_found(tmp_path, monkeypatch):
    db_path = tmp_path / 'state.db'
    store = Store(db_path)
    try:
        _init_predecessor(store, monkeypatch)
        seeded = _seed_stale_compaction_rows(store, delete_staging_before_migration=True)

        store.conn.execute('BEGIN IMMEDIATE')
        repair_compaction_file_paths.install(store.conn, None)
        store.conn.commit()
        repair_compaction_file_paths.validate(store.conn)

        # Discovery no longer raises FileNotFoundError and returns empty explanation.
        discovered = store.discovery.get_discovered_artists()
        assert len(discovered) == 1
        assert discovered[0]['because'] == []
        assert discovered[0]['fits'] == []

        # Dangling recipe/canvas/radio_session/action/setting were cleanly cleared.
        assert store.playlist_recipes.get_recipe(seeded['scope_id']) is None
        assert store.playlist_recipes.get_cluster_canvas(seeded['scope_id']) is None
        assert store.conn.execute("SELECT 1 FROM radio_sessions WHERE id='rs-stale'").fetchone() is None
        assert store.conn.execute('SELECT 1 FROM actions WHERE id=?', (seeded['action_id'],)).fetchone() is None
        assert store.conn.execute("SELECT 1 FROM settings WHERE key='rec_autotune_reference'").fetchone() is None
        assert store.conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert store.conn.execute('PRAGMA foreign_key_check').fetchall() == []
    finally:
        store.conn.close()
