"""Move ordered action backup inventories to managed files."""
import json

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import ACTION_BACKUPS

NAME = 'action_inventory_files'
DECLARATION = "backup_inventory TEXT NOT NULL DEFAULT '[]' CHECK(json_type(backup_inventory) IS 'array')"


def predecessor(statements):
    result = []
    for sql in statements:
        if sql.startswith('CREATE TABLE actions ('):
            start = sql.index('(') + 1
            sql = sql[:start] + DECLARATION + ', ' + sql[start:]
        result.append(sql)
    return tuple(result)


def install(conn, _context):
    for identity, raw in list(conn.execute("SELECT id,backup_inventory FROM actions WHERE backup_inventory<>'[]'")):
        value = json.loads(raw)
        ACTION_BACKUPS.write(conn, f'action:{identity}', value)
        if ACTION_BACKUPS.read(conn, f'action:{identity}') != value:
            raise MigrationError('Action backup inventory conversion was incomplete')
    conn.execute('ALTER TABLE actions DROP COLUMN backup_inventory')


def validate(conn):
    if any(row[1] == 'backup_inventory' for row in conn.execute('PRAGMA table_info(actions)')):
        raise MigrationError('Action backup inventories remain in SQLite')
