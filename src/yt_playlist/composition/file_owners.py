"""File roots for SQL readers, maintenance and private database cleanup."""
from contextlib import contextmanager, ExitStack
import tempfile
from types import SimpleNamespace

from yt_playlist.composition import vibe_models, vibe_provenance
from yt_playlist.core import (album_description_files, collection_recovery, evidence_ledger,
                              file_paths, onboarding_progress)
from yt_playlist.core.file_collection import retained_reader
from yt_playlist.repos import (embedding_files, metadata_runtime_files, profile_files,
                               recommendation_outputs, sample_files, served_facts)
from yt_playlist.repos.state_document_files import OWNERS as DOCUMENT_OWNERS


_GROUP_DOCUMENTS = SimpleNamespace(
    root_for_database=lambda path, memory_key: file_paths.root_for_database(path, memory_key, 'groups'),
)
_MODEL_FILES = {'vibe-provenance': vibe_provenance, 'vibe-models': vibe_models,
                'profiles': profile_files, 'embeddings': embedding_files}
_RETAINED = (evidence_ledger, served_facts, collection_recovery, _GROUP_DOCUMENTS,
             recommendation_outputs, metadata_runtime_files)


def owners():
    """Domains exposing the shared availability and reference queries."""
    return {**_MODEL_FILES, 'onboarding': onboarding_progress, **DOCUMENT_OWNERS}


def _domain_files(path, key):
    # These domains handle their own reads outside the SQL snapshot leases.
    return ((album_description_files.root_for_database(path, key), 'descriptions'),
            (sample_files.root_for_database(path, key), 'samples'))


def maintenance_roots(path, key, inbox):
    """Resolve the orphan collectors and the additional staged-file scans."""
    contracts = (*_domain_files(path, key),
                 (metadata_runtime_files.root_for_database(path, key), 'metadata-runtime'),
                 *((file_paths.root_for_database(path, key, domain), domain) for domain in DOCUMENT_OWNERS))
    if path is None:
        return contracts, ()
    pending = [root for root, _ in contracts]
    pending.append(inbox.path.parent)
    pending.extend(file_paths.root_for_database(path, key, domain) for domain in _MODEL_FILES)
    pending.extend(owner.root_for_database(path, key) for owner in
                   (evidence_ledger, collection_recovery, recommendation_outputs, served_facts))
    pending.append(file_paths.root_for_database(path, key, 'preparation'))
    return contracts, tuple(pending)


def retained_roots(session):
    """Cache paths only. Every SQL reader acquires its own leases."""
    path, key = session._db_path, session._evidence_key
    domains = tuple(owners())
    resolvers = tuple(owner.root_for_database for owner in _RETAINED)
    cache_key = (path, key, tempfile.gettempdir() if path is None else None, domains, resolvers)
    cached = getattr(session, '_retained_reader_roots', None)
    if cached is not None and cached[0] == cache_key:
        return cached[1]
    roots = [file_paths.root_for_database(path, key, domain) for domain in domains]
    roots.extend(resolve(path, key) for resolve in resolvers)
    unique = tuple(dict.fromkeys(roots))
    session._retained_reader_roots = (cache_key, unique)
    return unique


def private_roots(session):
    if session._db_path is not None:
        return
    yield from retained_roots(session)
    for root, _ in _domain_files(None, session._evidence_key):
        yield root
    # The feedback inbox lives with the writer and has no SQL reader lease.
    yield file_paths.root_for_database(None, session._evidence_key, 'playback-feedback')


@contextmanager
def readers(session):
    with ExitStack() as stack:
        for root in retained_roots(session):
            stack.enter_context(retained_reader(root))
        yield


def references(conn):
    for owner in owners().values():
        if owner.available(conn):
            yield from owner.references(conn)
