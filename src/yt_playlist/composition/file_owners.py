"""Finite FAO adoption inventory; schema and references stay in each owner.

This is a code inventory, not a persisted file or artifact registry.
"""
from contextlib import contextmanager, ExitStack

from yt_playlist.core import file_paths, onboarding_progress
from yt_playlist.composition import vibe_provenance
from yt_playlist.repos import profile_files, embedding_files
from yt_playlist.repos.state_document_files import OWNERS as DOCUMENT_OWNERS
from yt_playlist.composition import vibe_models
from yt_playlist.core.file_collection import retained_reader


def owners():
    return {'vibe-provenance': vibe_provenance, 'vibe-models': vibe_models,
            'profiles': profile_files, 'embeddings': embedding_files, 'onboarding': onboarding_progress,
            **DOCUMENT_OWNERS}


@contextmanager
def readers(path, memory_key):
    with ExitStack() as stack:
        for domain in owners():
            stack.enter_context(retained_reader(file_paths.root_for_database(path, memory_key, domain)))
        yield


def references(conn):
    for owner in owners().values():
        if owner.available(conn):
            yield from owner.references(conn)
