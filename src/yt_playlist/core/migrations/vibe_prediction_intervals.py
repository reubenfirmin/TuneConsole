"""Retain exact model score intervals for the Vibes range chart."""

from ..schema_contract import MigrationError

NAME = 'vibe_prediction_intervals'
COLUMN = 'interval90 TEXT CHECK(interval90 IS NULL OR json_valid(interval90))'


def install(conn, _context):
    conn.execute(f'ALTER TABLE predictions ADD COLUMN {COLUMN}')
    if conn.execute('SELECT 1 FROM recording_vibes WHERE prediction_id IS NOT NULL LIMIT 1').fetchone():
        # Old predictions have no saved interval. A bounded background pass
        # repredicts current recordings from their retained model heads.
        active = conn.execute("SELECT cursor FROM rec_vibe_pending WHERE group_key='*'").fetchone()
        phase = '*next' if active and active[0] else '*'
        conn.execute('INSERT OR IGNORE INTO rec_vibe_pending(group_key) VALUES (?)', (phase,))


def validate(conn):
    if conn.execute("SELECT 1 FROM schema_changes WHERE name='retire_vibe_intervals'").fetchone():
        return
    columns = {row[1] for row in conn.execute('PRAGMA table_info(predictions)')}
    if 'interval90' not in columns:
        raise MigrationError('Vibe prediction score interval is missing')
