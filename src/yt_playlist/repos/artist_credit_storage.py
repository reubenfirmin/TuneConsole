"""Immutable ordered artist credits and idempotent source captures.

Provider deliveries identify evidence. Without a delivery ID, a capture changes
only when that entry/source's ordered credit changes. Historical captures keep
their original IDs and times; identical text alone never proves redundancy.
"""
from dataclasses import replace
import json
from yt_playlist.core import sqlite as sqlite3

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.artist_credits import Credit, Member, bind_credit, normalize_credit
from yt_playlist.repos.artist_keys import canonical_id
from yt_playlist.repos import content_work, recording_metadata, vibe_model_queries
from yt_playlist.repos.recommendation_invalidation import queue_refresh

def prepare(conn, display_credit, structured, source, *, artist_ids=None):
    credit = normalize_credit(display_credit, structured, source)
    if artist_ids is not None:
        return bind_credit(credit, artist_ids)
    members = []
    for member in credit.members:
        provider_id = member.raw_id or member.raw_browse_id
        row = conn.execute('SELECT artist_id FROM artist_provider_ids WHERE provider=? AND provider_id=?',
                           (member.provider, provider_id)).fetchone() if provider_id else None
        members.append(replace(member, artist_id=row[0]) if row else member)
    return replace(credit, members=tuple(members))


def read(conn, credit_id):
    row = conn.execute('SELECT display_credit FROM artist_credits WHERE id=?', (credit_id,)).fetchone()
    if row is None:
        raise ValueError('Unknown artist credit')
    members = tuple(
        Member(artist_id, name, provider, raw_id, raw_browse_id, role, presence)
        for artist_id, name, provider, raw_id, raw_browse_id, role, presence in conn.execute(
            'SELECT artist_id,name,provider,raw_id,raw_browse_id,role,presence '
            'FROM artist_credit_members WHERE credit_id=? ORDER BY position',
            (credit_id,),
        )
    )
    return Credit(row[0], members)


def intern(conn, credit):
    if not conn.in_transaction:
        raise RuntimeError('Artist credit admission requires an outer transaction')
    digest = credit.digest()
    owners = {member.artist_id for member in credit.members if member.artist_id is not None}
    if owners:
        present = {row[0] for row in conn.execute('SELECT id FROM artists WHERE id IN ('
                   + ','.join('?' for _ in owners) + ')', tuple(owners))}
        if present != owners:
            raise sqlite3.IntegrityError('Artist credit contains an unknown artist identity')
    row = conn.execute('SELECT id FROM artist_credits WHERE content_digest=?', (digest,)).fetchone()
    if row:
        if read(conn, row[0]) != credit:
            raise sqlite3.IntegrityError('Artist credit digest collision or incomplete content')
        return row[0]
    credit_id = conn.execute(
        'INSERT INTO artist_credits(display_credit,content_digest) VALUES (?,?)',
        (credit.display_credit, digest),
    ).lastrowid
    conn.executemany(
        'INSERT INTO artist_credit_members('
        'credit_id,position,artist_id,name,provider,raw_id,raw_browse_id,role,presence'
        ') VALUES (?,?,?,?,?,?,?,?,?)',
        [
            (
                credit_id,
                position,
                member.artist_id,
                member.credit_text,
                member.provider,
                member.raw_id,
                member.raw_browse_id,
                member.role,
                member.presence,
            )
            for position, member in enumerate(credit.members)
        ],
    )
    return credit_id


def _clock(now):
    if type(now) not in (int, float) or not -1.7976931348623157e308 <= now <= 1.7976931348623157e308:
        raise ValueError('Artist credit capture time must be finite')


def _same_delivered_credit(conn, previous, current):
    """An identity redirect cannot turn a replay into changed source evidence."""
    old, new = read(conn, previous), read(conn, current)
    def canonical(credit):
        return replace(credit, members=tuple(replace(member, artist_id=canonical_id(conn, member.artist_id))
                                              for member in credit.members))
    return canonical(old) == canonical(new)


def capture(conn, entry_id, credit_id, source, now, *, delivery_key=None, kind='capture'):
    """Return (observation ID, may select) without replaying an old delivery."""
    if not conn.in_transaction:
        raise RuntimeError('Artist credit capture requires an outer transaction')
    _clock(now)
    if not isinstance(source, str) or not source or (delivery_key is not None and
            (not isinstance(delivery_key, str) or not delivery_key or len(delivery_key.encode()) > 4096)):
        raise ValueError('Invalid artist credit source delivery')
    old = None
    if delivery_key is not None:
        old = conn.execute('SELECT id,credit_id,retired,capture_kind FROM artist_credit_observations '
            'WHERE entry_id=? AND source=? AND delivery_key=?', (entry_id, source, delivery_key)).fetchone()
        if old:
            if old['credit_id'] != credit_id and not _same_delivered_credit(conn, old['credit_id'], credit_id):
                raise sqlite3.IntegrityError('A provider delivery cannot change its artist credit')
            if old['retired']:
                return old['id'], False
    if delivery_key is None:
        head = conn.execute('SELECT id,credit_id,capture_kind FROM artist_credit_observations '
                            'WHERE entry_id=? AND source=? AND is_capture_head=1', (entry_id, source)).fetchone()
        old = head if head and head['credit_id'] == credit_id else None
    if old:
        if old['capture_kind'] in ('legacy_capture', 'selection_snapshot'):
            raise ValueError('Historical artist captures cannot advance processing history')
        selected = conn.execute('UPDATE artist_credit_observations SET '
            'first_seen=CASE WHEN first_seen IS NULL THEN ? ELSE min(first_seen,?) END,'
            'last_seen=CASE WHEN last_seen IS NULL THEN ? ELSE max(last_seen,?) END,'
            'processing_count=processing_count+1 WHERE id=? RETURNING is_selected',
            (now, now, now, now, old['id'])).fetchone()
        # Another provider or an identity reconciliation may have supplied a
        # newer selection while this source's capture head stayed unchanged.
        return old['id'], bool(selected[0])
    conn.execute('UPDATE artist_credit_observations SET is_capture_head=0 '
                 'WHERE entry_id=? AND source=? AND is_capture_head=1', (entry_id, source))
    observation = conn.execute('INSERT INTO artist_credit_observations('
        'entry_id,credit_id,source,delivery_key,first_seen,last_seen,processing_count,capture_kind,is_capture_head) '
        'VALUES (?,?,?,?,?,?,1,?,1)',
        (entry_id, credit_id, source, delivery_key, now, now,
         'provider_delivery' if delivery_key is not None and kind == 'capture' else kind)).lastrowid
    return observation, True


def select(conn, entry_id, observation_id):
    row = conn.execute('SELECT credit_id,source,is_selected,retired FROM artist_credit_observations WHERE id=? AND entry_id=?',
                       (observation_id, entry_id)).fetchone()
    if row is None:
        raise ValueError('Selected artist evidence belongs to another entry')
    if row['retired']:
        raise ValueError('Artist credit capture expired; refresh the selection')
    credit = read(conn, row['credit_id'])
    if any(m.artist_id is None for m in credit.members):
        raise ValueError('Selected artist credit contains unresolved historical identities')
    desired = [(i, m.artist_id, m.credit_text, row['source']) for i, m in enumerate(credit.members)]
    change = update_projection(conn, entry_id, desired)
    if not row['is_selected']:
        _select_observation(conn, entry_id, observation_id)
    return change


def _select_observation(conn, entry_id, observation_id):
    conn.execute('UPDATE artist_credit_observations SET is_selected=0 WHERE entry_id=? AND is_selected=1 AND id<>?',
                 (entry_id, observation_id))
    changed = conn.execute('UPDATE artist_credit_observations SET is_selected=1 WHERE id=? AND entry_id=?',
                           (observation_id, entry_id)).rowcount
    if changed != 1:
        raise ValueError('Selected artist evidence belongs to another entry')


def update_projection(conn, entry_id, desired):
    """Return (recording, membership changed, recommendation changed), or None."""
    if not conn.in_transaction:
        raise RuntimeError('Artist credit projection requires an outer transaction')
    existing = {row['position']: tuple(row) for row in conn.execute(
        'SELECT position,artist_id,credit,source FROM entry_artists WHERE entry_id=? ORDER BY position', (entry_id,))}
    changed = [value for value in desired if existing.get(value[0]) != value]
    removed = any(position >= len(desired) for position in existing)
    if not changed and not removed:
        return None
    membership = removed or any(existing.get(v[0], (None, None))[1] != v[1] for v in changed)
    recommendation = removed or any(existing.get(v[0], ())[1:3] != v[1:3] for v in changed)
    for value in changed:
        conn.execute('INSERT INTO entry_artists(entry_id,position,artist_id,credit,source) VALUES (?,?,?,?,?) '
            'ON CONFLICT(entry_id,position) DO UPDATE SET artist_id=excluded.artist_id,'
            'credit=excluded.credit,source=excluded.source', (entry_id, *value))
    if removed:
        conn.execute('DELETE FROM entry_artists WHERE entry_id=? AND position>=?', (entry_id, len(desired)))
    recording, = conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (entry_id,)).fetchone()
    return recording, membership, recommendation


def publish(conn, changes, *, notify=True):
    """Finish complete credit replacements in their owner's transaction."""
    if not conn.in_transaction:
        raise RuntimeError('Artist credit publication requires an outer transaction')
    changes = [change for change in changes if change is not None]
    recordings = {recording for recording, membership, _ in changes if membership}
    before = vibe_model_queries.recording_artists(conn, recordings, projected=True)
    recording_metadata.refresh_credits(conn, recordings)
    vibe_model_queries.credit_changes(conn, before, vibe_model_queries.recording_artists(conn, recordings))
    for recording in dict.fromkeys(recording for recording, _, _ in changes):
        content_work.for_recording(conn, recording)
    if notify and any(recommendation for _, _, recommendation in changes):
        queue_refresh(conn)


def reconcile_current(conn, previous, target, source, now):
    """Rebind current projections while retaining immutable retired identities."""
    after = None
    changes = []
    while True:
        rows = conn.execute('SELECT DISTINCT entry_id FROM entry_artists '
            'WHERE artist_id=?' + (' AND entry_id>?' if after is not None else '') +
            ' ORDER BY entry_id LIMIT 128', (previous, *((after,) if after is not None else ()))).fetchall()
        if not rows:
            break
        for entry, in rows:
            check_cancellable_work()
            selected = conn.execute('SELECT credit_id FROM artist_credit_observations WHERE entry_id=? AND is_selected=1',
                                    (entry,)).fetchone()
            if selected is None:
                raise ValueError('Current artist projection has no selected evidence')
            credit = read(conn, selected[0])
            replacement = Credit(credit.display_credit, tuple(
                replace(m, artist_id=target) if m.artist_id == previous else m for m in credit.members))
            version = intern(conn, replacement)
            observation, _ = capture(conn, entry, version, 'identity_reconciliation:' + source, now,
                delivery_key=f'redirect:{previous}:{target}:{selected[0]}', kind='identity_reconciliation')
            # Account reconciliation does not turn the provider's original
            # current-source label into the reconciliation mechanism's label.
            current = conn.execute('SELECT position,artist_id,credit,source FROM entry_artists '
                                   'WHERE entry_id=? ORDER BY position', (entry,)).fetchall()
            changes.append(update_projection(conn, entry, [(p, target if a == previous else a, c, s)
                                                          for p, a, c, s in current]))
            _select_observation(conn, entry, observation)
        after = rows[-1][0]
    return changes
