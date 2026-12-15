"""Populated cutovers preserve documents and retry after a failed file write."""
from contextlib import closing
import json
import shutil
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular, schema_bootstrap
from yt_playlist.core.migrations import choice_learning_files
from yt_playlist.repos.state_document_files import CHOICES, TV, WORKERS, MODEL_STATE, LOCAL, SPOTIFY, PREPARATION, SYNC, FIT, REDIRECTS, MODEL_RUNS, Owner


@pytest.fixture(scope='module')
def file_batch_predecessor(tmp_path_factory):
    path = tmp_path_factory.mktemp('file-batch-predecessor') / 'state.db'
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            conn.execute('BEGIN')
            schema_bootstrap.install_release(conn, 1.)
        boundary = next(i for i, change in enumerate(regular.CHANGES) if change.name == choice_learning_files.NAME)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn)
    return path


@pytest.fixture
def file_batch_database(tmp_path, file_batch_predecessor):
    path = tmp_path / 'state.db'
    shutil.copyfile(file_batch_predecessor, path)
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        yield conn, path


def documents():
    return [
        ('choice_learned:choice_interests', CHOICES, 'choice_interests',
         {'id': 72, 'built_at': 10., 'document': {'inputs': ['same', None], 'weights': {'genre:dub': .7}}}),
        ('tv_prepared_pool', TV, 'pool', {'built_at': 3, 'items': [{'id': 'second'}, {'id': 'first'}]}),
        ('tv_draw', TV, 'draw', {'offset': 7, 'draws': ['a', 'a', 'b']}),
        ('daily_model_schedule', WORKERS, 'daily_model_schedule', {'next_at': 29, 'work': None}),
        ('catalog_artist_identity_sweep', WORKERS, 'catalog_artist_identity_sweep', {'after': [5, 'tail']}),
        ('catalog_provider_work_sweep', WORKERS, 'catalog_provider_work_sweep',
         {'metadata_search': True, 'cursor': 72, 'retries': {'19': 900, '43': 1200}}),
        ('catalog_youtube_credits_sweep', WORKERS, 'catalog_youtube_credits_sweep',
         {'next_at': 700, 'retries': {'31': 950}}),
        ('recording_model_state', MODEL_STATE, 'recording_model_state', {'revision': 4, 'generation': 'saved'}),
        ('local_music', LOCAL, 'local_music', {'folders': ['first', 'second'], 'enabled': False}),
        ('local_music_scan_checkpoint', LOCAL, 'local_music_scan_checkpoint', {'after': 'nested/file.flac'}),
        ('spotify_import_report', SPOTIFY, 'spotify_import_report', {'result': ['ordered', 'ordered']}),
        ('spotify_history_source:held', SPOTIFY, 'spotify_history_source:held', {'position': 19}),
        ('home_vibe_request', PREPARATION, 'home_vibe_request', {'id': 'pending', 'vibe': 'focus', 'phase': 'waiting'}),
        ('album_menu_refresh', PREPARATION, 'album_menu_refresh', {'epoch': 91, 'exclude': ['b', 'a'], 'updated_at': 12}),
        ('library_sync_attempt', SYNC, 'library_sync_attempt', {'attempt': 17, 'resources': ['songs', 'albums']}),
        ('library_sync_resources', SYNC, 'library_sync_resources', {'songs': {'after': 'cursor', 'seen': ['a', 'b']}}),
    ]


def test_populated_file_batch_preserves_history_order_and_restart(file_batch_database):
    conn, path = file_batch_database
    saved = documents()
    with conn:
        conn.executemany('INSERT OR REPLACE INTO settings VALUES (?,?)', [(key, json.dumps(value)) for key, _, _, value in saved])
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('choice_learning_id_high_water','100')")
    history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
    migrate(conn)
    assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:len(history)] == history
    assert CHOICES.read(conn, 'sequence') == 100
    for key, owner, name, value in saved:
        # recheck_untyped_youtube_sources resets the legacy cursor to restart metadata_search sweeps.
        expected = ({k: v for k, v in value.items() if k != 'cursor'}
                    if key == 'catalog_provider_work_sweep' else value)
        assert owner.read(conn, name) == expected
        assert not conn.execute('SELECT 1 FROM settings WHERE key=?', (key,)).fetchone()
    reopened = Store(path)
    try:
        reopened.init_schema()
        for key, owner, name, value in saved:
            expected = ({k: v for k, v in value.items() if k != 'cursor'}
                        if key == 'catalog_provider_work_sweep' else value)
            assert owner.read(reopened.conn, name) == expected
        assert not reopened.conn.execute('PRAGMA foreign_key_check').fetchall()
    finally:
        reopened.conn.close()


def test_file_failure_keeps_source_and_unapplied_migration_for_retry(file_batch_database, monkeypatch):
    conn, _ = file_batch_database
    key, _, name, value = documents()[0]
    with conn:
        conn.execute('INSERT INTO settings VALUES (?,?)', (key, json.dumps(value)))
    history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
    original = Owner.write
    def fail(owner, connection, identity, document):
        if owner == CHOICES and identity == name:
            raise OSError('Interrupted document publication')
        return original(owner, connection, identity, document)
    with monkeypatch.context() as patch:
        patch.setattr(Owner, 'write', fail)
        with pytest.raises(OSError, match='Interrupted document'):
            migrate(conn)
    assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version'))) == history
    assert json.loads(conn.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()[0]) == value
    assert CHOICES.reference(conn, name) is None
    migrate(conn)
    assert CHOICES.read(conn, name) == value


def test_sync_fit_and_redirect_documents_preserve_populated_values(file_batch_database):
    conn, path = file_batch_database
    account_progress = {'saved_songs': {'cursor': 'next page', 'revision': 4}}
    scope_progress = {'1': {'cursor': None, 'phase': 'partial', 'revision': 7}}
    fit = {'coefficients': {'relax': [0.1, 0.25]}, 'inputs': ['first', 'second']}
    proof = json.dumps({'source': 'catalog_artist_identity', 'shared_references': [['youtube', 'channel']],
                        'artists': [{'id': 1}, {'id': 2}]})
    with conn:
        account = conn.execute('INSERT INTO accounts(label,sync_progress) VALUES (?,?)',
                               ('Migration account', json.dumps(account_progress))).lastrowid
        conn.execute("INSERT INTO playlist_scopes(id,kind,sync_progress) VALUES ('migration-scope','app',?)",
                     (json.dumps(scope_progress),))
        conn.execute('UPDATE rec_vibe_pending SET acousticbrainz_fit=? WHERE position=0', (json.dumps(fit),))
        artist = conn.execute("INSERT INTO artists(name,provisional) VALUES ('Retired',0)").lastrowid
        target = conn.execute("INSERT INTO artists(name,provisional) VALUES ('Canonical',0)").lastrowid
        conn.execute("INSERT INTO artist_provider_ids VALUES ('youtube','canonical',?)", (target,))
        conn.execute('UPDATE artists SET redirect_artist_id=?,redirect_source=?,redirect_created_at=3 WHERE id=?',
                     (target, proof, artist))
        recording = conn.execute("INSERT INTO recordings(identity_key) VALUES ('retired-recording')").lastrowid
        target_recording = conn.execute("INSERT INTO recordings(identity_key) VALUES ('canonical-recording')").lastrowid
        conn.execute('UPDATE recordings SET redirect_recording_id=?,redirect_source=?,redirect_evidence=? WHERE id=?',
                     (target_recording, 'provider match', '{"references":["one","two"]}', recording))
    migrate(conn)
    reopened = Store(path)
    try:
        reopened.init_schema()
        assert SYNC.read(reopened.conn, f'account:{account}') == account_progress
        assert SYNC.read(reopened.conn, 'scope:migration-scope') == scope_progress
        assert FIT.read(reopened.conn, 'current') == fit
        assert REDIRECTS.read(reopened.conn, f'artist:{artist}') == {'source': proof}
        assert REDIRECTS.read(reopened.conn, f'recording:{recording}') == {
            'source': 'provider match', 'evidence': '{"references":["one","two"]}'}
        assert reopened.artists.resolve(artist) == target
        assert not reopened.conn.execute('PRAGMA foreign_key_check').fetchall()
    finally:
        reopened.conn.close()


@pytest.mark.parametrize('owner,name', [(CHOICES, 'choice_interests'), (MODEL_RUNS, 'restore:large')])
def test_large_model_documents_fit_their_sql_receipts_and_restart(file_batch_database, owner, name):
    conn, path = file_batch_database
    migrate(conn)
    value = {'model': 'x' * (16 * 1024 * 1024)}
    with conn:
        conn.execute('BEGIN')
        owner.write(conn, name, value)
    reopened = Store(path)
    try:
        reopened.init_schema()
        assert owner.read(reopened.conn, name) == value
        plan = ' '.join(row[3] for row in reopened.conn.execute(
            'EXPLAIN QUERY PLAN SELECT file_address FROM collection_file_writes WHERE kind=? AND owner_id=?',
            (owner.domain, name)))
        assert choice_learning_files.OWNER_INDEX in plan
    finally:
        reopened.conn.close()
