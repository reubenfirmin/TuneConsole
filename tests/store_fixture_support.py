"""Bind ordinary consumers to private copies of the shipped empty schema.

Admission, bootstrap, upgrade and repair tests construct or reopen real Stores.
Consumer fixtures reuse immutable SQL built below startup admission;
they retain real repositories, revision guards, repair and WAL configuration.
"""
from copy import deepcopy
from contextlib import closing, contextmanager, nullcontext
from yt_playlist.core import sqlite as sqlite3
from types import SimpleNamespace

import pytest

from yt_playlist.repos import repair
from yt_playlist.core.db_revisions import Revisions
from yt_playlist.core.connection import ConnectionRepo


def install_file_receipts(conn):
    from yt_playlist.core.destination_schema import statements

    for sql in statements():
        if sql.startswith(('CREATE TABLE collection_file_writes ', 'CREATE TABLE "collection_file_writes" ',
                           'CREATE UNIQUE INDEX ix_collection_file_address ',
                           'CREATE UNIQUE INDEX ix_collection_selected_', 'CREATE INDEX ix_collection_metadata_subject ')):
            conn.execute(sql)


@pytest.fixture
def without_query_timing(monkeypatch):
    """Keep real SQL, handle admission and locking below ordinary consumers.

    Query timing and slow-query reporting have their own diagnostic tests.
    """
    from yt_playlist.core.db_diagnostics import DiagnosticConnection
    from yt_playlist.core.db_handles import Connection

    monkeypatch.setattr(DiagnosticConnection, 'cursor', Connection.cursor)


@pytest.fixture
def native_sql_calls(monkeypatch):
    """Real SQLite beneath synchronous consumers of admitted, uncontended SQL.

    Handle admission and thread coordination retain their instrumented owners.
    These consumers still execute actual constraints, transactions and triggers.
    """
    use_native_sql_calls(monkeypatch)


def use_native_sql_calls(monkeypatch):
    """Supply native SQL below higher-scope fixture producers as well."""
    from yt_playlist.core.db_diagnostics import DiagnosticConnection
    from yt_playlist.core.db_handles import Connection

    for operation in ('execute', 'executemany'):
        monkeypatch.setattr(DiagnosticConnection, operation, getattr(Connection, operation))


@pytest.fixture
def file_consumer_store(tmp_path, _pristine_current_schema, monkeypatch):
    """Private WAL input for consumers that do not own snapshot construction."""
    with _file_consumer_store(tmp_path, _pristine_current_schema) as database:
        with reuse_reporting_reader(database, monkeypatch):
            yield database


@pytest.fixture
def uncontended_file_consumer_store(tmp_path, _pristine_current_schema, monkeypatch):
    """Real private SQL/files below consumers of successful snapshot coordination."""
    with _file_consumer_store(tmp_path, _pristine_current_schema, snapshot_guards=False) as database:
        with mock_snapshot_coordinator(database, monkeypatch):
            yield database


@contextmanager
def _file_consumer_store(tmp_path, pristine, *, snapshot_guards=True):
    from yt_playlist.repos import schema_inspection
    from yt_playlist.composition.store import Store

    directory = tmp_path / 'consumer'
    directory.mkdir()
    database = Store(directory / 'consumer.db')
    with closing(database.conn):
        # Consumers own SQL/files and transaction visibility. Their disposable
        # databases need no power-loss durability at copy, commit or cleanup.
        database.conn.execute('PRAGMA synchronous=OFF')
        initialize_consumer(database, pristine, snapshot_guards=snapshot_guards)
        database.conn.execute('PRAGMA wal_autocheckpoint=0')
        with schema_inspection.reuse_tables(database.conn):
            yield database


def _publication_preparation_input(store, monkeypatch):
    from yt_playlist.core.migrations import regular

    assert store.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == len(regular.CHANGES)


def revision_definitions(conn):
    """Read the snapshot trigger definitions from the private TEMP schema."""
    return tuple(conn.execute(
        "SELECT type,name,sql FROM sqlite_temp_schema "
        "WHERE type='trigger' AND name LIKE 'snapshot_revision_%' ORDER BY name").fetchall())


class PristineSchema(sqlite3.Connection):
    """Keep genuinely generated connection-local guards beside the SQL seed."""

    def capture_revisions(self, revisions):
        assert revisions.capture() == {}
        statements = [sql.replace('CREATE ', 'CREATE TEMP ', 1)
                      for _, _, sql in revision_definitions(revisions.conn)]
        self._revision_script = 'BEGIN;\n' + ';\n'.join(statements) + ';\nCOMMIT;'
        self._revision_state = deepcopy({name: value for name, value in vars(revisions).items()
                                         if name not in {'conn', '_lock'}})

    def bind_revisions(self, conn):
        # SQLite backup copies neither the private counters nor the TEMP guards.
        assert not conn.in_transaction
        Revisions.attach_workspace(conn)
        conn.executescript(self._revision_script)
        revisions = Revisions.__new__(Revisions)
        ConnectionRepo.__init__(revisions, conn)
        vars(revisions).update(deepcopy(self._revision_state))
        revisions.schema_version = conn.execute('PRAGMA main.schema_version').fetchone()[0]
        return revisions


_EMPTY_SCHEMA_BASE = None


def _empty_schema_base():
    global _EMPTY_SCHEMA_BASE
    if _EMPTY_SCHEMA_BASE is None:
        import atexit
        from tests.genre_catalog_support import bound_catalog

        base = sqlite3.connect(':memory:', factory=PristineSchema)
        base.execute('PRAGMA foreign_keys=ON')
        with pytest.MonkeyPatch.context() as patch:
            bound_catalog(patch, entries=())
            _bootstrap_consumer_schema(base, use_active_catalog=True)
        base.capture_revisions(Revisions(base))
        base.execute('PRAGMA query_only=ON')
        _EMPTY_SCHEMA_BASE = base
        atexit.register(base.close)
    return _EMPTY_SCHEMA_BASE


@contextmanager
def consumer_schema(*, entries=None, snapshot_guards=True):
    """Shipped SQL for consumers below admission, with optional genre bounds.

    This deliberately does not validate schema admission. Upgrade and startup
    owners must exercise their real validators separately.
    """
    from tests.genre_catalog_support import bound_catalog
    from yt_playlist.repos import genre_identity

    with closing(sqlite3.connect(':memory:', factory=PristineSchema)) as schema:
        schema.execute('PRAGMA foreign_keys=ON')
        if entries is not None:
            base = _empty_schema_base()
            base.backup(schema)
            if entries:
                with pytest.MonkeyPatch.context() as patch, schema:
                    bound_catalog(patch, entries=entries)
                    genre_identity.seed_catalog(schema)
            if snapshot_guards:
                base.bind_revisions(schema)
                schema._revision_script = base._revision_script
                schema._revision_state = deepcopy(base._revision_state)
        else:
            _bootstrap_consumer_schema(schema, use_active_catalog=False)
            if snapshot_guards:
                # Revisions owns the transaction that batches these TEMP guards.
                schema.capture_revisions(Revisions(schema))
        schema.execute('PRAGMA query_only=ON')
        yield schema


def _bootstrap_consumer_schema(conn, *, use_active_catalog):
    import pytest
    from yt_playlist.core import destination_schema
    from yt_playlist.core.sqlite_lifecycle import enable_incremental_auto_vacuum
    from yt_playlist.repos import genre_identity
    from yt_playlist.core.migrations import schema_bootstrap
    from yt_playlist.core.migrations import registry, regular

    enable_incremental_auto_vacuum(conn)
    with pytest.MonkeyPatch.context() as patch, conn:
        if use_active_catalog:
            document = destination_schema.definition()
            seeds = [sql for sql in document['destination_seeds'] if not sql.startswith(
                ('INSERT INTO "genre_alias"', 'INSERT INTO "genre_catalog"', 'INSERT INTO "genre_family"'))]
            patch.setattr(destination_schema, 'definition', lambda: {**document, 'destination_seeds': seeds})
        conn.execute('BEGIN')
        schema_bootstrap.bootstrap(conn, registry.MIGRATIONS, regular.CHANGES, 1., validation=lambda conn: None)
        if use_active_catalog:
            genre_identity.seed_catalog(conn)


def bounded_consumer_schema(entries, *, snapshot_guards=True):
    return consumer_schema(entries=entries, snapshot_guards=snapshot_guards)


def initialize_consumer(store, pristine, *, snapshot_guards=True, repair_on_bind=True):
    assert pristine.execute('PRAGMA query_only').fetchone()[0] == 1
    pristine.backup(store.conn)
    store._bind_repositories()
    if repair_on_bind:
        repair.run_once(store)
    if store._db_path is not None:
        mode = store.conn.execute('PRAGMA journal_mode=WAL').fetchone()[0]
        assert mode.lower() == 'wal'
    if snapshot_guards:
        store._snapshot_revisions = pristine.bind_revisions(store.conn)


@contextmanager
def _numbered_input(version, tmp_path, monkeypatch, *, snapshot_guards=False):
    from tests.genre_catalog_support import bound_catalog
    from yt_playlist.core.migrations.runner import RELEASE_VERSION

    assert version == RELEASE_VERSION, 'Pre-release schemas are reset rather than converted'
    bound_catalog(monkeypatch)
    with bounded_consumer_schema((('rock', 'Rock'), ('jazz', 'Jazz')), snapshot_guards=snapshot_guards) as schema:
        with _file_consumer_store(tmp_path, schema, snapshot_guards=snapshot_guards) as database:
            yield database, version



@contextmanager
def mock_snapshot_coordinator(store, monkeypatch):
    """Real private SQL reads/writes below consumers of snapshot coordination.

    Conflict detection and source-change races use actual guarded snapshots in
    their own tests. This helper supplies uncontended publication only.
    """
    from yt_playlist.core.db_revisions import Reads, Revisions
    from yt_playlist.core.worker_coordinator import finalizer

    @finalizer
    def publish(target, **kwargs):
        if store.conn.in_transaction:
            target()
        else:
            with store.conn:
                target()
        return True

    with reuse_reporting_reader(store, monkeypatch) as reader:
        reader._snapshot_reads = Reads()
        @finalizer
        def snapshot(**kwargs):
            if getattr(store, '_snapshot_revisions', None) is None:
                store._snapshot_revisions = Revisions(store.conn)
            changes = store.conn.total_changes
            revisions = store._snapshot_revisions
            version = store.conn.execute('PRAGMA data_version').fetchone()[0]

            @finalizer
            def is_current(*, allow_stale_tables=frozenset()):
                if (store._snapshot_revisions is not revisions
                        or store.conn.execute('PRAGMA data_version').fetchone()[0] != version):
                    return False
                # File admission reserves output paths without changing any
                # consumed catalog facts, as in the real guarded snapshots.
                return not any(revision > changes for (table, _), revision
                               in store._snapshot_revisions.capture().items()
                               if table not in allow_stale_tables | {'collection_file_writes'})

            return nullcontext(SimpleNamespace(
                store=reader, release_reader=lambda: None, publish=publish,
                publish_ordered=publish, is_current=is_current,
                _changes=changes, _schema=revisions.schema_version))

        monkeypatch.setattr(store, 'read_snapshot', snapshot)
        yield


@contextmanager
def reuse_reporting_reader(store, monkeypatch):
    """Reuse one real file reader below tests of reporting consumers.

    Snapshot/publication tests keep their real private snapshot connections.
    Reader-pool admission and time budgets have separate owners.
    """
    from yt_playlist.repos import schema_inspection
    from yt_playlist.composition.application_lifecycle import ApplicationLifecycle

    assert store._db_path is not None
    production_view = store.read_view
    with store._retained_readers():
        reader = store._make_reader()
        try:
            assert reader._read_only
            with monkeypatch.context() as patch, schema_inspection.reuse_tables(reader.conn):
                def read_view(**kwargs):
                    # Preparation caches are reused across actual admissions.
                    if kwargs.get('preparation'):
                        return production_view(**kwargs)
                    ApplicationLifecycle.attach_reader(store, reader)
                    return nullcontext(reader)

                patch.setattr(store, 'read_view', read_view)
                yield reader
        finally:
            reader.conn.close()
