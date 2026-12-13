"""Publish recovery ownership changes inside the owning repository transaction."""
from contextlib import contextmanager


REFERENCES = {
    'actions': "id,recovery_filename",
    'action_steps': 'id,recovery_filename',
    'playlist_scopes': 'id,canvas_id,canvas_recovery_filename,recipe_id,recipe_recovery_filename',
    'radio_sessions': 'id,recovery_filename',
    'road_trip_recipes': 'id,draft_id,recovery_filename',
    'artists': 'id,discovery_recovery_filename',
    'settings': "key,value->>'recovery_filename'",
}
OWNED = {
    'actions': "1",
    'action_steps': 'recovery_filename IS NOT NULL',
    'playlist_scopes': 'canvas_recovery_filename IS NOT NULL OR recipe_recovery_filename IS NOT NULL',
    'radio_sessions': 'recovery_filename IS NOT NULL',
    'road_trip_recipes': 'recovery_filename IS NOT NULL',
    'artists': 'discovery_recovery_filename IS NOT NULL',
    'settings': "CASE WHEN key IN ('recording_model_state','artist_model_state','library_sync_attempt',"
                "'taste_saved_checkpoint','taste_saved_comparison') OR key GLOB 'spotify_*_record:*' "
                "THEN value->>'recovery_filename' END IS NOT NULL",
}


def changed(conn):
    if not conn.in_transaction:
        raise ValueError('Recovery ownership publication requires a transaction')
    if conn.execute('UPDATE collection_file_writes SET ownership_revision=ownership_revision+1 WHERE id=0').rowcount != 1:
        raise ValueError('Missing collection recovery ownership revision')


def references(conn, table, where, parameters):
    rows = {tuple(row) for row in conn.execute(
        f'SELECT {REFERENCES[table]} FROM {table} WHERE ({where}) AND ({OWNED[table]})', parameters)}
    if table == 'actions':
        from yt_playlist.repos.state_document_files import ACTION_BACKUPS
        rows.update(('backup', action, item['position'], item.get('retained_filename'))
                    for action, in conn.execute(f'SELECT id FROM actions WHERE {where}', parameters)
                    for item in ACTION_BACKUPS.read(conn, f'action:{action}') or [])
        rows.update(('step', *row) for row in conn.execute(
            'SELECT id,recovery_filename FROM action_steps WHERE recovery_filename IS NOT NULL '
            f'AND action_id IN (SELECT id FROM actions WHERE {where})', parameters))
    return rows


@contextmanager
def changing(conn, table, where, parameters):
    """Compare only the operation's owners, including action-step cascades."""
    with conn.atomic(join=True):
        before = references(conn, table, where, parameters)
        yield
        if before != references(conn, table, where, parameters):
            changed(conn)


def revision(conn):
    row = conn.execute('SELECT ownership_revision FROM main.collection_file_writes WHERE id=0').fetchone()
    if row is None:
        raise ValueError('Missing collection recovery ownership revision')
    return row[0]
