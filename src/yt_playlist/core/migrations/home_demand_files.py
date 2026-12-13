"""Move temporary Home controls, requests and held windows to files."""
import json

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import PREPARATION

NAME = 'home_demand_files'
KEYS = ('album_menu_tuning', 'album_menu_refresh', 'home_vibe_request',
        'choice_window:albums', 'choice_window:mixes', 'choice_window:radio')


def install(conn, _context):
    for key in KEYS:
        row = conn.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        if row is not None:
            _publish(conn, key, json.loads(row[0]))
            conn.execute('DELETE FROM settings WHERE key=?', (key,))
    row = conn.execute('SELECT evidence_maintenance FROM collection_file_writes WHERE id=0').fetchone()
    state = json.loads(row[0]) if row[0] else {}
    for format, value in state.pop('windows', {}).items():
        _publish(conn, f'choice_window:{format}', value)
    if row[0] is not None:
        conn.execute('UPDATE collection_file_writes SET evidence_maintenance=? WHERE id=0', (json.dumps(state),))


def _publish(conn, key, value):
    PREPARATION.write(conn, key, value)
    if PREPARATION.read(conn, key) != value:
        raise MigrationError('Home demand conversion was incomplete')


def validate(conn):
    if conn.execute('SELECT 1 FROM settings WHERE key IN (?,?,?,?,?,?)', KEYS).fetchone():
        raise MigrationError('Home demand remains in settings')
    if conn.execute("SELECT 1 FROM schema_changes WHERE name='file_receipt_and_publication_cutover'").fetchone():
        return
    if conn.execute(
        "SELECT 1 FROM collection_file_writes WHERE id=0 AND evidence_maintenance IS NOT NULL "
        "AND evidence_maintenance<>'' AND (NOT json_valid(evidence_maintenance) "
        "OR json_type(evidence_maintenance,'$.windows') IS NOT NULL)"
    ).fetchone():
        raise MigrationError('Invalid or unretired evidence_maintenance JSON in SQLite')
