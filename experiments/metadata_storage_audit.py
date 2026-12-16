"""Read-only SQL/index accounting for the #494 metadata storage investigation."""
import argparse
import json
from pathlib import Path
import sqlite3
import time

from tests.library_image.schema_coordinates import read_schema
from experiments.audio_lab_tools.support import research_metadata
from yt_playlist.core.sqlite_lifecycle import begin_read, enable_query_only


def audit(path):
    started = time.monotonic()
    conn = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
    try:
        enable_query_only(conn)
        begin_read(conn)
        definitions = research_metadata.storage_definitions(conn)
        owners = {name for name, (kind, _, _) in definitions.items() if kind == 'table' and (
            name.startswith(('metadata_', 'entry_metadata_', 'recording_metadata_', 'provider_state_'))
            or name in {'provider_attempts', 'provider_attempt_fields', 'enrichment_provider_state'})}
        sizes = research_metadata.storage_sizes(conn)
        tables = {}
        for name in sorted(owners):
            indexes = {index: dict(sizes.get(index, {}), sql=sql)
                       for index, (kind, owner, sql) in definitions.items() if kind == 'index' and owner == name}
            tables[name] = dict(sizes.get(name, {}), rows=research_metadata.table_row_count(conn, name),
                indexes=indexes, sql=definitions[name][2])
        return {'source': str(path.resolve()), 'access': 'mode=ro; query_only=ON; pinned SQL transaction',
            'sqlite': sqlite3.sqlite_version, 'source_sql_bytes': path.stat().st_size,
            'sqlite_user_version': research_metadata.user_version(conn),
            'schema_version': read_schema(conn)['schema'],
            'tables': tables, 'runtime_files': research_metadata.runtime_file_storage(conn),
            'sql_metadata_bytes': sum(table.get('bytes', 0) for table in tables.values()),
            'index_metadata_bytes': sum(index.get('bytes', 0) for table in tables.values() for index in table['indexes'].values()),
            'seconds': time.monotonic() - started}
    finally:
        conn.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    report = audit(args.database)
    args.output.write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps({key: report[key] for key in ('source', 'schema_version', 'sql_metadata_bytes',
                                                  'index_metadata_bytes', 'seconds')}))
