"""Finite FAO adoption inventory; schema and references stay in each owner.

This is a code inventory, not a persisted file or artifact registry.
"""
from contextlib import contextmanager, ExitStack

from . import file_paths, profile_files, vibe_provenance, embedding_files, vibe_models, onboarding_progress
from .file_collection import retained_reader


def owners():
    return {'vibe-provenance': vibe_provenance, 'vibe-models': vibe_models,
            'profiles': profile_files, 'embeddings': embedding_files, 'onboarding': onboarding_progress}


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
