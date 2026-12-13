"""Store retention progress and active listening windows on the shared receipt owner."""
from yt_playlist.repos.state_document_files import PREPARATION


DEFAULT = {'pending': 0, 'phase': 'inventory', 'checkpoint_after': ''}
_COLUMNS = {
    'pending': 'maintenance_pending',
    'phase': 'maintenance_phase',
    'checkpoint_after': 'maintenance_checkpoint_after',
}


def state(conn):
    row = conn.execute(
        'SELECT maintenance_pending,maintenance_phase,maintenance_checkpoint_after '
        'FROM collection_file_writes WHERE id=0'
    ).fetchone()
    if row is None:
        return dict(DEFAULT)
    return {
        'pending': DEFAULT['pending'] if row[0] is None else int(row[0]),
        'phase': DEFAULT['phase'] if row[1] is None else row[1],
        'checkpoint_after': DEFAULT['checkpoint_after'] if row[2] is None else row[2],
    }


def update(conn, changes):
    if not changes:
        return
    assignments = []
    params = []
    for key, value in changes.items():
        col = _COLUMNS.get(key)
        if col is None:
            raise ValueError(f'Unsupported evidence maintenance field: {key}')
        assignments.append(f'{col}=?')
        params.append(int(value) if key == 'pending' else str(value))
    conn.execute(f"UPDATE collection_file_writes SET {','.join(assignments)} WHERE id=0", params)


def window(conn, format):
    value = PREPARATION.read(conn, f'choice_window:{format}')
    if value is None:
        return None
    value.pop('updated_at')
    return value


def write_window(conn, format, value, at):
    name = f'choice_window:{format}'
    if value:
        conn.execute('UPDATE collection_file_writes SET id=id WHERE 0')
        old = PREPARATION.read(conn, name)
        if old is None or old.get('updated_at') is None or (at is not None and old['updated_at'] <= at):
            PREPARATION.write(conn, name, {**value, 'updated_at': at})
    else:
        PREPARATION.clear(conn, name)
