#!/usr/bin/env python3
"""Compile the current destination definition outside application startup.

This maintenance build constructs an empty schema in an isolated directory. It
does not open an installed database or run a populated historical upgrade. The
result contains the frozen numbered contract for upgrades, complete optimized
destination DDL, initial SQL state, and its regular change history.
"""
import argparse
from base64 import b85encode
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
from yt_playlist.core import sqlite as sqlite3
from tempfile import TemporaryDirectory
import zlib


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / 'src/yt_playlist/core/migrations/schema'


def compile_workspaces():
    from yt_playlist.core.migrations.workspace_schema import SCHEMAS

    workspaces = {}
    for name, statements in SCHEMAS.items():
        with TemporaryDirectory(prefix=f'tuneconsole-workspace-{name}-') as root:
            path = Path(root) / f'{name}.db'
            with closing(sqlite3.connect(path)) as conn:
                conn.execute('PRAGMA page_size=1024')
                for sql in statements:
                    conn.execute(sql)
                conn.commit()
            workspaces[name] = b85encode(zlib.compress(path.read_bytes(), level=9)).decode('ascii')
    return json.dumps(workspaces, sort_keys=True, indent=2) + '\n'


def _objects(conn):
    # Tables precede views and guards. Insertion happens before guards, so seed
    # construction does not replay invalidation/capture side effects.
    return [sql for sql, in conn.execute(
        "SELECT sql FROM main.sqlite_schema WHERE sql IS NOT NULL "
        "AND name NOT LIKE 'sqlite_%' ORDER BY CASE type "
        "WHEN 'table' THEN 0 WHEN 'view' THEN 1 WHEN 'index' THEN 2 ELSE 3 END,name")]


def _seeds(conn):
    # SQLite's dumper owns literal escaping, including blobs, newlines and
    # quoted identifiers. Explicit row IDs reconstruct AUTOINCREMENT sequences;
    # its internal sqlite_sequence statements must not become application DDL.
    # History timestamps belong to the caller's transaction, not this build.
    omitted = ('INSERT INTO "schema_changes"',
               'INSERT INTO "sqlite_sequence"')
    return [sql for sql in conn.iterdump()
            if sql.startswith('INSERT INTO ') and not sql.startswith(omitted)]


def compile_definition():
    previous_home = os.environ.get('YT_PLAYLIST_HOME')
    try:
        with TemporaryDirectory(prefix='tuneconsole-schema-definition-') as workspace:
            os.environ['YT_PLAYLIST_HOME'] = workspace
            from yt_playlist.core import destination_schema
            from yt_playlist.core.migrations import regular, schema_bootstrap
            from yt_playlist.core.migrations.runner import Context

            release = destination_schema.release_definition()
            boundary = destination_schema.RELEASE_CHANGE
            changes = regular.CHANGES[boundary:]
            if release['regular_history'] != [[change.version, change.name] for change in regular.CHANGES[:boundary]]:
                raise RuntimeError('The release history differs from the frozen v0.1.23 baseline')
            with closing(sqlite3.connect(':memory:')) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute('PRAGMA foreign_keys=ON')
                conn.execute('BEGIN IMMEDIATE')
                schema_bootstrap.install_release(conn, 0.)
                for change in changes:
                    change.apply(conn, Context(0.))
                    change.validate(conn)
                    conn.execute('INSERT INTO schema_changes VALUES (?,?,?)', (change.version, change.name, 0.))
                if conn.execute('PRAGMA foreign_key_check').fetchone():
                    raise RuntimeError('The compiled destination contains an invalid foreign key')
                if any(path.is_file() for path in Path(workspace).rglob('*')):
                    raise RuntimeError('Empty schema construction created external files')
                return {
                    'format': destination_schema.FORMAT,
                    'numbered_history': release['numbered_history'],
                    'regular_history': [*release['regular_history'], *([c.version, c.name] for c in changes)],
                    'destination_statements': _objects(conn),
                    'destination_seeds': _seeds(conn),
                }
    finally:
        if previous_home is None:
            os.environ.pop('YT_PLAYLIST_HOME', None)
        else:
            os.environ['YT_PLAYLIST_HOME'] = previous_home


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, default=OUTPUT,
                        help='directory for the generated schema resource')
    parser.add_argument('--workspaces-only', action='store_true',
                        help='compile private workspace images in the migration directory')
    args = parser.parse_args()
    if args.workspaces_only:
        target = OUTPUT.parent if args.output_dir == OUTPUT else args.output_dir
        target.mkdir(parents=True, exist_ok=True)
        output = target / 'workspaces.json'
        output.write_text(compile_workspaces(), encoding='utf-8')
        print(output)
        return
    document = compile_definition()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False)+'\n').encode()
    output = args.output_dir / 'current.json'
    output.write_bytes(data)
    print(json.dumps({'path': str(output), 'sha256': hashlib.sha256(data).hexdigest(),
                      'bytes': len(data), 'statements': len(document['destination_statements']),
                      'seed_statements': len(document['destination_seeds']),
                      'numbered_version': document['numbered_history'][-1][0],
                      'regular_version': document['regular_history'][-1][0]}, sort_keys=True))


if __name__ == '__main__':
    main()
