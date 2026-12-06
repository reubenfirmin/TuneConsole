"""Radio checkpoint ownership and revision fencing; no provider operations."""
from yt_playlist.core import collection_recovery, radio_checkpoint_policy

SELECTED_REVISION = 'SELECT id,revision FROM radio_sessions WHERE selected=1'


def write_checkpoint(conn, owner, account, scope, phase, revision, reference, now, *, observed):
    changed = conn.execute('''
        INSERT INTO radio_sessions(id,account_id,playlist_scope_id,status,revision,recovery_filename,
            recovery_digest,recovery_bytes,updated_at) VALUES (?,?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET account_id=excluded.account_id,playlist_scope_id=excluded.playlist_scope_id,
            status=excluded.status,revision=excluded.revision,recovery_filename=excluded.recovery_filename,
            recovery_digest=excluded.recovery_digest,recovery_bytes=excluded.recovery_bytes,
            updated_at=excluded.updated_at
        WHERE (radio_sessions.revision IS NULL AND excluded.revision=1)
            OR (radio_sessions.id=? AND radio_sessions.account_id IS excluded.account_id
                AND radio_sessions.revision=excluded.revision-1)
    ''', (owner, account, scope, phase, revision, *reference, now, observed)).rowcount
    if changed != 1:
        raise ValueError('Radio episode identity cannot be reassigned or resurrected')


def select_session(conn, owner):
    conn.execute('UPDATE radio_sessions SET selected=0 WHERE selected=1 AND id<>?', (owner,))
    conn.execute('UPDATE radio_sessions SET selected=1 WHERE id=? AND selected=0', (owner,))


@collection_recovery.pinned_read
def load(conn):
    return _load(conn, project=True)


@collection_recovery.pinned_read
def load_published(conn):
    """Read the immutable checkpoint before current catalog projections."""
    return _load(conn, project=False)


def _load(conn, *, project):
    row = conn.execute('SELECT * FROM radio_sessions WHERE selected=1').fetchone()
    if row is None:
        return None,None
    state = collection_recovery.read(row['recovery_filename'],row['recovery_digest'],row['recovery_bytes'],
                                     kind='radio-session',owner=row['id'])
    if not project:
        return state,(row['id'],row['revision'])
    radio_checkpoint_policy.project_queue(state,row,list(conn.execute('SELECT q.*,r.identity_key FROM radio_queue_items q '
        'JOIN recordings r ON r.id=q.recording_id WHERE q.session_id=? ORDER BY q.position',(row['id'],))))
    return state,(row['id'],row['revision'])
