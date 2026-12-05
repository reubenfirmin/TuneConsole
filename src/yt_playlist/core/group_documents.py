"""Locate the former group-file directory for bounded orphan collection."""
from pathlib import Path
import tempfile


def root_for_database(path, memory_key):
    if path:
        database = Path(path).resolve()
        return database.with_name(database.name + '.groups')
    return Path(tempfile.gettempdir()) / 'tuneconsole-groups' / memory_key
