"""Remove dead legacy orphan keys from settings after C382 cutover (issue 2308)."""
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.core.sql import in_placeholders

NAME = 'retire_orphan_settings_keys'

RETIRED_SETTINGS = (
    'auto_sync_plays',
    'bridge_token',
    'discovery:album_cursor',
    'home_stance',
    'radio_active',
    'rec_content_cov_bucket',
    'repair_phantom_takeout_seen',
    'trend_spotlight_last_shown_at',
    'trend_spotlight_last_signature',
)
RETIRED_PREFIXES = ('discovery:scanned:',)


def install(conn, _context):
    marks = in_placeholders(RETIRED_SETTINGS)
    conn.execute(f'DELETE FROM settings WHERE key IN ({marks})', RETIRED_SETTINGS)
    for prefix in RETIRED_PREFIXES:
        conn.execute('DELETE FROM settings WHERE key GLOB ?', (prefix + '*',))


def validate(conn):
    marks = in_placeholders(RETIRED_SETTINGS)
    row = conn.execute(f'SELECT key FROM settings WHERE key IN ({marks}) LIMIT 1', RETIRED_SETTINGS).fetchone()
    if row is not None:
        raise MigrationError('Retired settings key remains: ' + row[0])
    for prefix in RETIRED_PREFIXES:
        row = conn.execute('SELECT key FROM settings WHERE key GLOB ? LIMIT 1', (prefix + '*',)).fetchone()
        if row is not None:
            raise MigrationError('Retired settings key remains: ' + row[0])
