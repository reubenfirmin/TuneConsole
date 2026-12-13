"""Move retained completion dates into history and retire their duplicate columns."""
import json

from .. import destination_schema
from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions


NAME = 'consolidate_enrichment_history'
FIRST = "enrichment_run_history->>'$[0][1]'"
LAST = "enrichment_run_history->>'$[#-1][1]'"
DATES = 'first_enriched_at REAL,last_enriched_at REAL,'
PROJECTION = f'r.{FIRST} AS first_enriched_at,r.{LAST} AS last_enriched_at'


def predecessor_sql(name, sql):
    """The supported installed layout before this conversion."""
    if name == 'recordings':
        return sql.replace('created_at REAL,genre_key', 'created_at REAL,' + DATES + 'genre_key', 1)
    if name == 'catalog_tracks':
        return sql.replace(PROJECTION, 'r.first_enriched_at,r.last_enriched_at', 1)
    return sql


def install(conn, _context):
    updates = []
    for recording, first, last, encoded in conn.execute(
            'SELECT id,first_enriched_at,last_enriched_at,enrichment_run_history FROM recordings').fetchall():
        history = json.loads(encoded)
        dates = {event[1] for event in history}
        for run, at, refresh in (('retained-first-checks', first, 0), ('retained-repeat-checks', last, 1)):
            if at is not None and at not in dates:
                history.append([run, at, refresh if first is not None else 0])
                dates.add(at)
        history.sort(key=lambda event: event[1])
        if history != json.loads(encoded):
            updates.append((json.dumps(history, separators=(',', ':')), recording))
    conn.executemany('UPDATE recordings SET enrichment_run_history=? WHERE id=?', updates)
    # Switch the view before dropping columns so dependent views and triggers
    # remain valid throughout SQLite's ALTER TABLE checks.
    current_view = conn.execute("SELECT sql FROM sqlite_schema WHERE type='view' AND name='catalog_tracks'").fetchone()[0]
    catalog = current_view.replace('r.first_enriched_at,r.last_enriched_at', PROJECTION, 1)
    conn.execute('DROP VIEW catalog_tracks')
    conn.execute(catalog)
    conn.execute('ALTER TABLE recordings DROP COLUMN first_enriched_at')
    conn.execute('ALTER TABLE recordings DROP COLUMN last_enriched_at')


def validate(conn):
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='schema_changes'").fetchone():
        if conn.execute("SELECT 1 FROM schema_changes WHERE name='catalog_credits_and_relationships_cutover'").fetchone():
            return
    sql = definitions(conn, ('recordings',)).get('recordings', '')
    if any(name in sql for name in ('first_enriched_at', 'last_enriched_at')):
        raise MigrationError('Duplicate enrichment date storage remains')
