"""Resolve captured playlist targets for action recovery."""
from yt_playlist.repos import playlist_scopes


ACTION_TRANSITIONS = {
    'draft': {'cancelled'},
    'planned': {'executing', 'executed', 'delete_pending', 'delete_failed', 'failed', 'cancelled'},
    'pending': {'executing', 'executed', 'failed', 'cancelled'},
    'executing': {'executed', 'delete_pending', 'delete_failed', 'failed'},
    'executed': {'undoing', 'delete_pending', 'delete_failed'},
    'delete_pending': {'executed', 'delete_failed'},
    'delete_failed': {'delete_pending', 'executed', 'undoing'},
    'undoing': {'undo_failed', 'undone'}, 'undo_failed': {'undoing'},
    'failed': {'executing', 'cancelled'},
}
STEP_TRANSITIONS = {
    'prepared': {'pending', 'cancelled'},
    'pending': {'uncertain', 'failed', 'creating', 'created', 'restoring', 'deleting', 'remote_complete', 'complete', 'cancelled'},
    'uncertain': {'failed', 'remote_complete', 'complete', 'restoring'},
    'failed': {'pending', 'uncertain', 'deleting', 'restoring', 'creating', 'created', 'remote_complete', 'complete', 'cancelled'},
    'creating': {'pending', 'created', 'failed', 'remote_complete'},
    'created': {'restoring', 'remote_complete', 'complete'},
    'restoring': {'remote_complete', 'failed', 'complete'},
    'deleting': {'failed', 'remote_complete', 'complete'},
    'remote_complete': {'complete'},
}


def transition(previous, current, *, step=False):
    transitions = STEP_TRANSITIONS if step else ACTION_TRANSITIONS
    if previous != current and current not in transitions.get(previous, ()):
        raise ValueError('Invalid action step transition' if step else 'Invalid action status transition')


def status(conn, identity, current):
    row = conn.execute('SELECT status FROM actions WHERE id=?', (identity,)).fetchone()
    if row:
        transition(row[0], current)


def step(conn, identity, action, target_id, position, operation, value, phase, backup):
    prior = conn.execute('SELECT * FROM action_steps WHERE id=?', (identity,)).fetchone()
    if target_id is not None and not conn.execute('SELECT 1 FROM action_targets WHERE id=? AND action_id=?',
                                                 (target_id, action)).fetchone():
        raise ValueError('Action step belongs to another action target')
    if prior is None:
        return
    if tuple(prior[key] for key in ('action_id', 'target_id', 'position', 'operation')) != (action, target_id, position, operation):
        raise ValueError('Committed action step identity cannot change')
    transition(prior['phase'], phase, step=True)
    if prior['backup_status'] == 'verified' and tuple(backup[1:]) != tuple(
            prior[key] for key in ('backup_digest', 'backup_bytes', 'backup_status')):
        raise ValueError('Committed backup content cannot change')
    for key, incoming in (('creation_marker', value.get('marker')), ('created_provider_id_snapshot', value.get('created_id'))):
        # SQLite stores these snapshots as TEXT, including local playlist IDs.
        incoming = str(incoming) if incoming is not None else None
        if prior[key] is not None and prior[key] != incoming:
            raise ValueError('A committed recovery creation cannot change its marker or destination')


def target(conn, action_id, role, position, *, account=None, remote=None, membership=None):
    prior = conn.execute('SELECT * FROM action_targets WHERE action_id=? AND role=? AND position=?',
                         (action_id, role, position)).fetchone()
    if (prior and prior['resolution_reason'] == 'membership_snapshot_mismatch' and account is None
            and prior['unresolved_membership_ref_id'] == membership
            and prior['provider_playlist_id_snapshot'] == remote):
        return prior['id']
    if (prior and account is not None and membership is None
            and prior['account_id'] == account and prior['provider_playlist_id_snapshot'] == remote
            and prior['resolution_reason'] is None):
        # A copy may already have been removed by Undo. Keep its committed
        # target identity while recording the completed recovery step.
        return prior['id']
    retained = conn.execute('SELECT playlist_scope_id,account_id FROM playlists WHERE id=?',
                            (membership,)).fetchone() if membership is not None else None
    scope = None
    reason = None
    if retained and retained['playlist_scope_id'] is not None:
        owner = conn.execute('SELECT provider_playlist_id FROM playlist_scopes WHERE id=?',
                             (retained['playlist_scope_id'],)).fetchone()
        if (account is not None and account != retained['account_id']) or (remote is not None and remote != owner[0]):
            raise ValueError('Action target disagrees with its retained membership')
        account, remote, scope = retained['account_id'], owner[0], retained['playlist_scope_id']
    elif membership is not None:
        reason = 'missing_membership'
    if remote is None:
        remote = f'@unresolved-membership:{membership}'
    if not isinstance(remote, str) or not remote:
        raise ValueError('Action target requires its captured remote identifier')
    if account is not None and type(account) is not int:
        raise ValueError('Action account requires an integer identity')
    known = conn.execute('SELECT id FROM accounts WHERE id=?', (account,)).fetchone() if account is not None else None
    if not known:
        reason = reason or ('missing_account' if account is not None else 'unrecorded_account')
    elif scope is None and not remote.startswith('@unresolved-membership:'):
        scope = playlist_scopes.ensure(conn, remote, account)
    values = (known[0] if known else None, None if known else account, scope, remote,
              membership if retained else None, None if retained else membership, reason)
    columns = ('account_id', 'unresolved_account_id', 'playlist_scope_id', 'provider_playlist_id_snapshot',
               'membership_ref_id', 'unresolved_membership_ref_id', 'resolution_reason')
    if prior:
        if tuple(prior[column] for column in columns) != values:
            raise ValueError('A committed action target cannot change')
        return prior['id']
    if scope is not None and not conn.execute('SELECT 1 FROM playlist_scopes s WHERE s.id=? '
            "AND s.provider_playlist_id=? AND ((s.kind='shared' AND s.account_id IS NULL) "
            "OR (s.kind='account' AND s.account_id=?) OR (s.kind='app' AND s.account_id IS NULL "
            'AND EXISTS(SELECT 1 FROM playlists m WHERE m.playlist_scope_id=s.id AND m.account_id=?)))',
            (scope, remote, values[0], values[0])).fetchone():
        raise ValueError('Action target disagrees with its account or scope')
    return conn.execute('INSERT INTO action_targets(action_id,role,position,' + ','.join(columns) + ') '
                        'VALUES (?,?,?,?,?,?,?,?,?,?)', (action_id, role, position, *values)).lastrowid
