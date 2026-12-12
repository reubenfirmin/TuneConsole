"""Keep refresh requests, prepared rows and listener progress across counter removal."""
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import LISTENER, PATTERNS, PREPARATION

NAME = 'retire_recommendation_counters'
KEYS = ('recommendation_evidence_revision', 'content_input_revision')
TRIGGERS = "SELECT name,sql FROM sqlite_schema WHERE type='trigger' AND instr(sql,?)"


def _listener(conn, name):
    saved = LISTENER.read(conn, name)
    if not saved:
        return
    payload = saved['payload']
    for data in (payload, payload.get('current', {})):
        inputs = data.get('inputs')
        if not isinstance(inputs, list) or len(inputs) != 8:
            continue
        del inputs[1]
        # Keep the captured history, including any outstanding date corrections.
        # Add only the two play facts the previous replay did not record.
        cutoff = data.get('through', data.get('until'))
        if isinstance(inputs[1], list) and len(inputs[1]) == 4 and cutoff is not None:
            inputs[1].extend(conn.execute(
                'SELECT COALESCE(SUM(recording_id),0),COUNT(CASE WHEN local_completed_at<=? THEN 1 END) '
                'FROM play_events WHERE played_at<=?', (cutoff, cutoff)).fetchone())
    LISTENER.write(conn, name, saved)


def install(conn, _context):
    for name, sql in conn.execute(TRIGGERS, (KEYS[0],)).fetchall():
        # Two historical trigger bodies exist, with either one paired UPDATE
        # or two separate UPDATEs. Preserve the original event and WHEN clause.
        header, _, body = sql.partition(' BEGIN ')
        update = 'UPDATE settings SET value=CAST(value AS INTEGER)+1 WHERE key'
        refresh = f"{update}='recommendation_refresh_revision';"
        if not name.startswith('rec_capture_') or body not in (
                f"{update} IN ('recommendation_refresh_revision','recommendation_evidence_revision'); END",
                f"{refresh} {update}='recommendation_evidence_revision'; END"):
            raise MigrationError(f'Unexpected recommendation trigger {name}')
        conn.execute(f'DROP TRIGGER "{name}"')
        conn.execute(f'{header} BEGIN {refresh} END')
    conn.execute('DELETE FROM settings WHERE key IN (?,?)', KEYS)
    checkpoint = PREPARATION.read(conn, 'content_preparation_full')
    if checkpoint and 'evidence' in checkpoint:
        del checkpoint['evidence']
        PREPARATION.write(conn, 'content_preparation_full', checkpoint)
    for name in ('permanent', 'replay'):
        _listener(conn, name)
    saved = PATTERNS.read(conn, 'current')
    if saved and 'listening_inputs' in saved['document']:
        # Keep the report visible. Check existing history on the next pass.
        saved['document']['listening_inputs'][:2] = [0] * 6
        PATTERNS.write(conn, 'current', saved)


def validate(conn):
    if (conn.execute('SELECT 1 FROM settings WHERE key IN (?,?)', KEYS).fetchone()
            or conn.execute(TRIGGERS, (KEYS[0],)).fetchone()):
        raise MigrationError('Obsolete recommendation counters remain')
