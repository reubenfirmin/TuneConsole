"""Remove obsolete score labels without recalculating any Vibe evidence."""
import json

from ..schema_contract import MigrationError
from .optimize_schema_views import served_vibe_fits_sql
from .vibe_version_removal import LABEL_INDEXES, LABELS

NAME = 'retire_vibe_labels'


def install(conn, _context):
    # C285 shipped both with and without optional labels.
    if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='vibe_versions'").fetchone():
        return
    for name in LABEL_INDEXES:
        conn.execute(f'DROP INDEX "{name}"')
    for table, column in LABELS.items():
        conn.execute(f'ALTER TABLE "{table}" DROP COLUMN "{column}"')
    conn.execute('DROP TABLE vibe_versions')

    # Keep the original floating point score, including on partially updated recordings.
    rows = conn.execute(
        "SELECT id,acousticbrainz_estimates FROM recordings WHERE acousticbrainz_estimates<>'{}' "
        "AND EXISTS (SELECT 1 FROM json_each(acousticbrainz_estimates) WHERE type='array')"
    ).fetchall()
    for recording, raw in rows:
        scores = {vibe: value[0] if isinstance(value, list) else value
                  for vibe, value in json.loads(raw).items()}
        conn.execute('UPDATE recordings SET acousticbrainz_estimates=? WHERE id=?',
                     (json.dumps(scores, separators=(',', ':')), recording))
    conn.execute('DROP VIEW served_vibe_fits')
    conn.execute(served_vibe_fits_sql(provider_score='e.value'))


def validate(conn):
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='vibe_versions'").fetchone():
        raise MigrationError('Retired Vibe versions still exist')
    for table, column in LABELS.items():
        if any(row[1] == column for row in conn.execute(f'PRAGMA table_info("{table}")')):
            raise MigrationError(f'{table} still stores retired Vibe labels')
