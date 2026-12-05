"""Remove settings for the retired prepared Home menu allocator."""

from ..schema_contract import MigrationError


NAME = 'retire_home_menu_controls'
KEYS = ('rec_param:bandit_exploration', 'rec_param:bandit_size_power')


def install(conn, _context):
    # Choice evidence and its live window remain useful after whole-menu
    # allocation retires. Only the two unread allocator settings go away.
    conn.execute('DELETE FROM settings WHERE key IN (?, ?)', KEYS)


def validate(conn):
    if conn.execute('SELECT 1 FROM settings WHERE key IN (?, ?)', KEYS).fetchone():
        raise MigrationError('Retired Home menu controls remain installed')
