"""Resolve maintenance roots at composition, separate from file-port work."""
from pathlib import Path

from yt_playlist.composition.file_owners import maintenance_roots
from yt_playlist.controllers.managed_file_retention import ManagedFileRetention
from yt_playlist.core import file_paths
from yt_playlist.repos.managed_file_retention import ManagedFileRetentionRepo


def managed_retention(database, inbox, memory_key, *, store=None):
    path = database._db_path
    old_deliveries = file_paths.root_for_database(path, memory_key, 'metadata')
    contracts, pending_roots = maintenance_roots(path, memory_key, inbox)
    retired_roots = (
        file_paths.root_for_database(path, memory_key, 'policies'),
        file_paths.root_for_database(path, memory_key, 'policy-history'),
        old_deliveries,
        file_paths.root_for_database(path, memory_key, 'archives'),
        file_paths.root_for_database(path, memory_key, 'groups'),
        file_paths.root_for_database(path, memory_key, 'annotations'),
        file_paths.root_for_database(path, memory_key, 'preparation'),
    )
    legacy_shard_roots = tuple(
        file_paths.root_for_database(path, memory_key, domain)
        for domain in ('recommendations', 'collections', 'vibe-models')
    )
    retired_files = ()
    retired_globs = ()
    if path:
        db = Path(path).resolve()
        retired_roots += (
            file_paths.root_for_database(path, memory_key, 'legacy-journals'),
            db.with_name(db.name + '.playback-feedback.sqlite3.observations'),
        )
        retired_files = (
            db.with_name(db.name + '.compaction.json'),
            db.with_name(db.name + '.compaction.lock'),
            db.with_name(db.name + '.handles.lock'),
            db.with_name(db.name + '.playback-feedback.sqlite3.lock'),
            db.parent / 'ppr_shadow_log.jsonl',
        )
        retired_globs = ((db.parent, f'.{db.name}.compaction-*'),)
    return ManagedFileRetention(
        database, ManagedFileRetentionRepo(store or database), contracts, pending_roots,
        retired_roots=retired_roots, retired_files=retired_files, retired_globs=retired_globs,
        legacy_shard_roots=legacy_shard_roots,
    )
