"""The database and both sets of files stay usable across interrupted cutovers."""
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import time

import pytest

from tests.core.test_repository_publication_guards_2249 import install_publication_predecessor
from yt_playlist.composition.store import Store
from yt_playlist.core import album_description_files, fao
from yt_playlist.core.migrations import managed_layout, migrate, plain_files, retire_credit_checkpoint
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import COMMANDS


def test_plain_saved_commands_survive_upgrade_cleanup_and_restart(tmp_path):
    database = tmp_path / 'state.db'
    installed = Store(database)
    definitions = [{'id': 'saved', 'name': 'Saved command', 'argv': ['example'], 'triggers': []}]
    with closing(installed.conn) as conn:
        install_publication_predecessor(installed, 335)
        with closing(installed.retention), conn.atomic():
            COMMANDS.write(conn, 'definitions', definitions)
            path, = COMMANDS.references(conn)
            path.write_bytes(fao.read(path).bytes)

    upgraded = Store(database)
    with closing(upgraded.conn):
        upgraded.init_schema()
        with closing(upgraded.retention), upgraded.read_view(pinned=True) as reader:
            assert fao.read(path).info.compressed
            assert COMMANDS.read(reader.conn, 'definitions') == definitions
            upgraded.retention.maintain_managed_files(time.time() + 7200)
            assert COMMANDS.read(reader.conn, 'definitions') == definitions

    restarted = Store(database)
    with closing(restarted.conn):
        restarted.init_schema()
        with closing(restarted.retention):
            assert COMMANDS.read(restarted.conn, 'definitions') == definitions


def test_retry_before_and_after_file_commit(tmp_path, monkeypatch, request):
    store = Store(tmp_path / 'managed.db')
    request.addfinalizer(store.conn.close)
    install_publication_predecessor(store, 335)
    conn = store.conn
    root = album_description_files.directory(conn)
    originals = {}
    with conn.atomic():
        for usage, key in enumerate(('first', 'second'), 1):
            raw = album_description_files.document('{"value":"' + key + '"}')
            digest = sha256(raw).hexdigest()
            path = root / digest[:2] / (digest + '.json')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
            originals[key] = path, raw
            conn.execute("""INSERT INTO album_description_requests
                (usage_id,reservation_key,provider,period,usage_kind,units,created_at,evidence_filename,evidence_digest)
                VALUES (?,?,'deepseek',?,'requests',4,42,?,?)""", (usage, key, usage, str(path), digest))

    def references():
        return {key: Path(path) for key, path in conn.execute(
            'SELECT reservation_key,evidence_filename FROM album_description_requests')}

    def interrupt(*args, **kwargs):
        raise RuntimeError('interrupted')

    with monkeypatch.context() as trial:
        trial.setattr(managed_layout, '_check_path', interrupt)
        with pytest.raises(RuntimeError, match='interrupted'):
            migrate(conn)
    assert references() == {key: path for key, (path, raw) in originals.items()}
    assert all(fao.read(path).bytes == raw for path, raw in originals.values())

    busy = max(path for path, _ in originals.values())
    with fao.read(busy), pytest.raises(MigrationError, match='busy'):
        migrate(conn)
    converted = references()
    assert managed_layout._manifest(conn).exists()
    for key, (path, raw) in originals.items():
        assert path.exists() == (path == busy)
        assert converted[key] != path and fao.read(converted[key]).bytes == raw
    monkeypatch.setattr(plain_files, 'upgrade', interrupt)
    migrate(conn)
    assert references() == converted
    assert not busy.exists() and not managed_layout._manifest(conn).exists()
    retire_credit_checkpoint.validate(conn)
    migrate(conn)
