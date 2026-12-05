"""Resolve maintenance roots at composition, separate from file-port work."""
from pathlib import Path
from tempfile import gettempdir

from yt_playlist.controllers.managed_file_retention import ManagedFileRetention
from yt_playlist.core import (file_paths,
    album_description_files, sample_files, metadata_runtime_files)
from yt_playlist.repos.managed_file_retention import ManagedFileRetentionRepo


def collection_repository(conn):
    """Bind the historical explicit-connection cleanup entry point."""
    from yt_playlist.core.maintenance_context import MaintenanceDatabase
    from yt_playlist.core.connection_lock import ConnectionLock
    from yt_playlist.repos.collection_retention import CollectionRetentionRepo
    return CollectionRetentionRepo(MaintenanceDatabase(conn, ConnectionLock(), None, lambda: False))


def collect_collections(conn):
    """Run explicit cleanup to completion, unless a reader still owns the batch."""
    from yt_playlist.controllers.collection_retention import CollectionCollector
    from yt_playlist.core.collection_recovery import directory
    collector = CollectionCollector(directory(conn))
    repository = collection_repository(conn)
    try:
        while not collector.files.complete or collector.files.batch is not None:
            collector.step(repository)
            if collector.files.batch is not None:
                break
        return collector.files.removed
    finally:
        collector.close()


def managed_retention(database, inbox, memory_key):
    path = database._db_path
    # The retired delivery directory is collected after the SQL cutover. It
    # must remain addressable until the collector has removed its old files.
    old_deliveries = (Path(path).resolve().with_name(Path(path).name + '.metadata') if path else
                      Path(gettempdir()) / 'tuneconsole-metadata' / str(memory_key))
    contracts = (
        (file_paths.root_for_database(path, memory_key, 'policies'), 'policies'),
        (file_paths.root_for_database(path, memory_key, 'policy-history'), 'policy-history'),
        (old_deliveries, 'metadata-deliveries'),
        (album_description_files.root_for_database(path, memory_key), 'descriptions'),
        (sample_files.root_for_database(path, memory_key), 'samples'),
        (file_paths.root_for_database(path, memory_key, 'archives'), 'archives'),
        (metadata_runtime_files.root_for_database(path, memory_key), 'metadata-runtime'),
    )
    if path:
        contracts += ((file_paths.root_for_database(path, memory_key, 'legacy-journals'), 'legacy-journals'),)
    # One preparation parent covers every installed domain, including stages
    # no longer written by runtime code. This resolution performs no SQL or I/O.
    pending_roots = (tuple(root for root, _ in contracts) + (inbox.path.parent,) + tuple(
        file_paths.root_for_database(path, memory_key, domain) for domain in (
            'vibe-provenance', 'vibe-models', 'profiles', 'embeddings',
            'evidence', 'groups', 'collections', 'recommendations', 'served', 'preparation'))
        if path else ())
    return ManagedFileRetention(database, ManagedFileRetentionRepo(database), contracts, pending_roots)
