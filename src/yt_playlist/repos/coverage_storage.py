"""Read a coverage database into a disposable copy after validating it."""
from contextlib import closing
import sqlite3


def copy_coverage_database(path, snapshot):
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as source:
        integrity = source.execute('PRAGMA integrity_check(10)').fetchall()
        if integrity != [('ok',)]:
            raise ValueError(f'SQLite integrity check failed: {integrity}')
        if (len(source.execute('SELECT version FROM coverage_schema').fetchall()) != 1
                or source.execute('PRAGMA foreign_key_check').fetchall()):
            raise ValueError('Invalid coverage schema or references')
        with closing(sqlite3.connect(snapshot)) as target:
            source.backup(target)
