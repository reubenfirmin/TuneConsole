"""Deliberate real SQL/file checks beneath mocked collection controller cases."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.store_fixture_support import file_consumer_store, native_sql_calls, without_query_timing
from tests.legacy_recommendation_fixture_support import recommendations
from yt_playlist.core import collection_recovery, fao
from yt_playlist.core.migrations import collection_file_layout
from yt_playlist.repos import recommendation_outputs, recommendation_setting_outputs, sync_state
from yt_playlist.composition.store import Store

pytestmark = pytest.mark.usefixtures('native_sql_calls', 'without_query_timing')


def controller(store, workflow):
    return {'radio': store.radio_checkpoints, 'playlist': store.playlist_recipes, 'sync': store.sync}[workflow]


def read(store, workflow):
    if workflow == 'radio':
        return store.radio_checkpoints.load()[0]
    if workflow == 'playlist':
        return store.playlist_recipes.get_recipe('PLAYLIST')
    return store.sync.state()


def save(store, workflow, value, now):
    if workflow == 'radio':
        return store.radio_checkpoints.save(json.dumps(value), expected=store.radio_checkpoints.load()[1])
    if workflow == 'playlist':
        return store.playlist_recipes.set_recipe('PLAYLIST', value, now)
    return store.sync.finish_attempt(now, value)


@pytest.mark.parametrize('workflow', ['radio', 'playlist', 'sync'])
@pytest.mark.parametrize('failure', ['file', 'status'])
def test_collection_interruption_retains_the_prior_checkpoint_and_pending_record_across_restart(
        file_consumer_store, monkeypatch, workflow, failure):
    store = file_consumer_store
    account = store.accounts.upsert_account('Owner', None, True)
    radio_playlist = (store.playlists.create_video_playlist(
        'Radio', [{'video_id': 'radio-song', 'title': 'Song', 'artist': 'Artist'}],
        account_id=account, generated=True, now=1) if workflow == 'radio' else None)
    values = {
        'radio': dict(version=2, phase='playing', episode_id='episode', identity=None,
                      app_owned=True, local_id=radio_playlist, tracks=[]),
        'playlist': dict(media='video'),
        'sync': dict(status='complete', accounts={}, resources={}),
    }
    first = {**values[workflow], 'marker': 'first'}
    save(store, workflow, first, 10)
    prior = read(store, workflow)
    owner = controller(store, workflow)
    files = owner.recovery if workflow == 'sync' else owner.files
    method = {'radio': 'publish', 'playlist': 'publish_recipe', 'sync': 'finish_attempt'}[workflow]
    target, operation = (files, 'publish_reserved') if failure == 'file' else (owner.repository, method)
    second = {**values[workflow], 'marker': 'second'}

    def interrupted(*args, **kwargs):
        raise OSError('collection interruption')

    with monkeypatch.context() as patch:
        patch.setattr(target, operation, interrupted)
        with pytest.raises(OSError, match='collection interruption'):
            save(store, workflow, second, 20)
    assert read(store, workflow) == prior
    assert not store.conn.in_transaction
    with closing(sqlite3.connect(store._db_path)) as observer:
        observer.row_factory = sqlite3.Row
        rows = [dict(row) for row in observer.execute(
            'SELECT * FROM collection_file_writes WHERE id>0 AND kind=? ORDER BY id',
            ({'radio': 'radio-session', 'playlist': 'playlist-recipe', 'sync': 'library-sync'}[workflow],))]
    assert [row['file_status'] for row in rows] == ['ready', 'pending']
    root = collection_recovery.directory(store.conn)
    pending = root / 'by-id' / f"{rows[-1]['id'] % 256:02x}" / f"{rows[-1]['id']}.json"
    assert pending.exists() is (failure == 'status')
    if pending.exists():
        assert fao.read(pending).bytes

    restarted = Store(store._db_path)
    try:
        restarted.init_schema()
        assert read(restarted, workflow) == prior
        save(restarted, workflow, second, 30)
        assert read(restarted, workflow)['marker'] == 'second'
        selected = restarted.conn.execute('SELECT * FROM collection_file_writes WHERE kind=? ORDER BY id DESC LIMIT 1',
                                         (rows[-1]['kind'],)).fetchone()
        assert selected['file_status'] == 'ready'
        path = root / 'by-id' / f"{selected['id'] % 256:02x}" / f"{selected['id']}.json"
        assert path.is_file()
        assert path.stem != selected['content_digest']
        assert not restarted.conn.execute('PRAGMA foreign_key_check').fetchone()
    finally:
        restarted.conn.close()


def restore_chunk_columns(conn, *, with_display_manifest=False):
    # The layout upgrade predates the retirement of publication chunks and inline display_manifest.
    for name in ('id', 'generation_id', 'filename', 'built_at', 'expires_at',
                 'pool_id', 'first_rank', 'last_rank'):
        conn.execute(f'ALTER TABLE collection_file_writes ADD COLUMN chunk_{name}')
    if with_display_manifest:
        conn.execute('ALTER TABLE collection_file_writes ADD COLUMN display_manifest TEXT')


def installed_file(root, encoded):
    digest = hashlib.sha256(encoded).hexdigest()
    path = root / digest[:2] / (digest + '.json')
    fao.write(path, encoded)
    return str(path), digest, len(encoded)


def test_installed_collection_document_remains_writable_after_restart(file_consumer_store):
    store = file_consumer_store
    account = store.accounts.upsert_account('Owner', None, True)
    radio_playlist = store.playlists.create_video_playlist(
        'Radio', [{'video_id': 'radio-song', 'title': 'Song', 'artist': 'Artist'}],
        account_id=account, generated=True, now=1)
    save(store, 'radio', dict(version=2, phase='playing', episode_id='episode', identity=None,
                              app_owned=True, local_id=radio_playlist, tracks=[]), 10)
    save(store, 'playlist', dict(media='video', marker='installed'), 10)
    save(store, 'sync', dict(status='complete', accounts={}, resources={}), 10)
    trip = store.road_trip.save_road_trip_recipe(None, 'Road Trip', 50, [], [], 60, 10)
    draft = dict(revision='saved-order', picks=['second', 'first', 'second'], banned=['third'])
    store.road_trip.save_road_trip_draft(trip, draft, 20)

    # Model both SQL column and saved-setting references alongside numeric bodies.
    sync = sync_state.head(store.conn)
    prior_sync = read(store, 'sync')
    sync_path, _, _ = installed_file(collection_recovery.directory(store.conn),
                                      fao.read(sync['recovery_filename']).bytes)
    recipe = store.conn.execute("SELECT recipe_id FROM playlist_scopes WHERE id='PLAYLIST'").fetchone()[0]
    installed = installed_file(collection_recovery.directory(store.conn),
        collection_recovery.encode('playlist-recipe', recipe, dict(media='video', marker='installed')))
    age = fao.read(installed[0]).info
    with store.conn.atomic():
        restore_chunk_columns(store.conn)
        # The layout migration reads the installed setting representation;
        # background_document_files later moves that head into its file owner.
        store.conn.execute('INSERT INTO settings(key,value) VALUES (?,?)',
                           ('library_sync_attempt', json.dumps({**sync, 'recovery_filename': sync_path})))
        store.conn.execute('UPDATE playlist_scopes SET recipe_recovery_filename=?,recipe_recovery_digest=?,'
                           'recipe_recovery_bytes=? WHERE recipe_id=?',
                           (*installed, recipe))
    with pytest.raises(ValueError, match='path'):
        collection_recovery.read(*installed, kind='playlist-recipe', owner=recipe)
    with store.conn.atomic():
        collection_file_layout.install(store.conn, None)
        collection_file_layout.validate(store.conn)
        converted_sync = store.conn.execute("SELECT value FROM settings WHERE key='library_sync_attempt'").fetchone()[0]
        sync_state.save_head(store.conn, json.loads(converted_sync))
        store.conn.execute("DELETE FROM settings WHERE key='library_sync_attempt'")
    converted = store.conn.execute("SELECT recipe_recovery_filename FROM playlist_scopes WHERE id='PLAYLIST'").fetchone()[0]
    assert collection_recovery.record_id(converted) is not None
    assert fao.read(converted).info.mtime_ns == age.mtime_ns
    collection_file_layout.cleanup(store.conn)
    assert not Path(installed[0]).exists() and not Path(sync_path).exists()
    assert read(store, 'sync') == prior_sync
    assert read(store, 'playlist')['marker'] == 'installed'
    save(store, 'playlist', dict(media='video', marker='updated'), 20)
    before = [tuple(row) for row in store.conn.execute(
        'SELECT file_address,content_digest,file_status,selected FROM collection_file_writes ORDER BY id')]
    restored = Store(store._db_path)
    try:
        restored.init_schema()
        assert all(read(restored, name) == read(store, name) for name in ('radio', 'playlist', 'sync'))
        assert restored.road_trip.get_road_trip_draft(trip) == draft
        assert [tuple(row) for row in restored.conn.execute(
            'SELECT file_address,content_digest,file_status,selected FROM collection_file_writes ORDER BY id')] == before
        assert not restored.conn.execute('PRAGMA foreign_key_check').fetchone()
    finally:
        restored.conn.close()


def test_saved_radio_and_report_conversion_survive_an_interrupted_upgrade(file_consumer_store):
    conn = file_consumer_store.conn
    restore_chunk_columns(conn, with_display_manifest=True)
    root = recommendation_outputs.directory(conn)
    surface = recommendation_outputs.RADIO_SEED_SURFACE
    raw = '{"tracks":[]}'
    saved = installed_file(root, recommendation_outputs.encode(surface, '', raw))
    part = installed_file(root, recommendation_outputs.encode('model_health', '0', 'report'))
    manifest = dict(surface='model_health', parts=[[64, *part]], part_count=1)
    with conn.atomic():
        conn.execute('INSERT INTO settings(key,value) VALUES (?,?)', (recommendation_outputs.RADIO_SEED_SETTING,
                     json.dumps(dict(filename=saved[0], content_digest=saved[1], byte_size=saved[2], menu_id='saved'))))
        # Temporarily relax the post-C379 display_key CHECK to seed a historical prepared-display row.
        sql = conn.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name='collection_file_writes'").fetchone()[0]
        version, = conn.execute('PRAGMA main.schema_version').fetchone()
        conn.execute('PRAGMA writable_schema=ON')
        try:
            conn.execute(
                "UPDATE main.sqlite_schema SET sql=? WHERE type='table' AND name='collection_file_writes'",
                (sql.replace("AND kind='recommendation-output'", "AND kind IN ('recommendation-output','prepared-display')", 1),),
            )
            conn.execute(f'PRAGMA main.schema_version={version + 1}')
        finally:
            conn.execute('PRAGMA writable_schema=RESET')
        conn.execute('INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status,'
                     "display_key,display_manifest) VALUES ('prepared-display',?,?,?,'ready','prepared_report:model_health',?)",
                     (*part, json.dumps(manifest)))
    with pytest.raises(ValueError, match='path'):
        recommendation_outputs.read(*saved, surface=surface, chunk_key='')
    with pytest.raises(RuntimeError, match='interrupted'), conn.atomic():
        collection_file_layout.install(conn, None)
        raise RuntimeError('interrupted')
    assert json.loads(conn.execute('SELECT value FROM settings WHERE key=?',
                                   (recommendation_outputs.RADIO_SEED_SETTING,)).fetchone()[0])['filename'] == saved[0]
    assert Path(saved[0]).is_file() and Path(part[0]).is_file()
    with conn.atomic():
        collection_file_layout.install(conn, None)
        collection_file_layout.validate(conn)
    collection_file_layout.cleanup(conn)
    collection_file_layout.cleanup(conn)
    assert not Path(saved[0]).exists() and not Path(part[0]).exists()
    migrated_ref = json.loads(conn.execute('SELECT value FROM settings WHERE key=?',
                                           (recommendation_outputs.RADIO_SEED_SETTING,)).fetchone()[0])
    assert migrated_ref['menu_id'] == 'saved'
    assert recommendation_outputs.read(migrated_ref['filename'], migrated_ref['content_digest'],
                                       migrated_ref['byte_size'], surface=surface, chunk_key='') == raw
    from yt_playlist.repos.state_document_files import PREPARATION
    assert conn.execute(
        "SELECT 1 FROM collection_file_writes WHERE kind='recommendation-output' AND display_key='prepared_report:model_health'"
    ).fetchone()
    converted = PREPARATION.read(conn, 'prepared_report:model_health')
    assert recommendation_outputs.read(*converted['parts'][0][1:],
                                       surface='model_health', chunk_key='0') == 'report'
