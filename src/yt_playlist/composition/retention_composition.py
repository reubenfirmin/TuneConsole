"""Resolve maintenance roots at composition, separate from file-port work."""
from pathlib import Path

from yt_playlist.controllers.managed_file_retention import ManagedFileRetention
from yt_playlist.core import file_paths, album_description_files
from yt_playlist.repos import sample_files, metadata_runtime_files
from yt_playlist.repos.state_document_files import OWNERS as DOCUMENT_OWNERS
from yt_playlist.repos.managed_file_retention import ManagedFileRetentionRepo


def managed_retention(database, inbox, memory_key, *, store=None):
    path = database._db_path
    old_deliveries = file_paths.root_for_database(path, memory_key, 'metadata')
    contracts = (
        (album_description_files.root_for_database(path, memory_key), 'descriptions'),
        (sample_files.root_for_database(path, memory_key), 'samples'),
        (metadata_runtime_files.root_for_database(path, memory_key), 'metadata-runtime'),
        *((file_paths.root_for_database(path, memory_key, domain), domain) for domain in DOCUMENT_OWNERS),
    )
    retired_roots = (
        file_paths.root_for_database(path, memory_key, 'policies'),
        file_paths.root_for_database(path, memory_key, 'policy-history'),
        old_deliveries,
        file_paths.root_for_database(path, memory_key, 'archives'),
        file_paths.root_for_database(path, memory_key, 'groups'),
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
    # Active domains checked for abandoned .fao-pending-* stages.
    pending_roots = (tuple(root for root, _ in contracts) + (inbox.path.parent,) + tuple(
        file_paths.root_for_database(path, memory_key, domain) for domain in (
            'vibe-provenance', 'vibe-models', 'profiles', 'embeddings',
            'evidence', 'collections', 'recommendations', 'served', 'preparation'))
        if path else ())
    return ManagedFileRetention(
        database, ManagedFileRetentionRepo(store or database), contracts, pending_roots,
        retired_roots=retired_roots, retired_files=retired_files, retired_globs=retired_globs,
    )
