"""Locate the former group-file directory for bounded orphan collection."""
from . import file_paths


def root_for_database(path, memory_key):
    return file_paths.root_for_database(path, memory_key, 'groups')
