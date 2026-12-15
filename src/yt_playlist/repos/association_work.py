"""SQLite checkpoints and relational events for recording-association steps."""
import json

from yt_playlist.repos.state_document_files import REDIRECTS, WORKERS

STEPS = ('assigned', 'discovery', 'keys', 'redirected', 'model')
STEP_BITS = {step: 1 << idx for idx, step in enumerate(STEPS)}
MARKER = 'ix_recording_association_unfinished'


def _compact_evidence(value):
    if isinstance(value, dict):
        compacted = {}
        for key, item in value.items():
            if key == 'candidates' and isinstance(item, (dict, list)):
                if item:
                    compacted['candidate_count'] = len(item)
                continue
            cleaned = _compact_evidence(item)
            if cleaned is not None and cleaned != [] and cleaned != {}:
                compacted[key] = cleaned
        return compacted
    if isinstance(value, list):
        return [cleaned for item in value
                if (cleaned := _compact_evidence(item)) is not None and cleaned != [] and cleaned != {}]
    return value


def _parse_evidence(evidence):
    if evidence is None:
        return {}
    if isinstance(evidence, dict):
        return _compact_evidence(evidence)
    if isinstance(evidence, str):
        parsed = json.loads(evidence) if evidence else {}
        if not isinstance(parsed, dict):
            raise ValueError('Association evidence must be an object')
        return _compact_evidence(parsed)
    raise ValueError('Association evidence must be an object')


def complete(conn, association, step):
    if association is None:
        return
    if step not in STEP_BITS or not conn.in_transaction:
        raise ValueError('Association step requires its owning write unit')
    conn.execute(
        'UPDATE track_sources SET association_work_steps = association_work_steps | ? '
        'WHERE association_work_id = ?',
        (STEP_BITS[step], association),
    )


def append(conn, video, recording, previous, source, evidence, at):
    if not conn.in_transaction:
        raise RuntimeError('Recording association history requires an outer transaction')
    row = conn.execute('SELECT id FROM track_sources WHERE video_id=?', (video,)).fetchone()
    if row is None:
        raise ValueError('Unknown recording association YouTube source')
    entry_id = row[0]
    parsed = _parse_evidence(evidence)
    raw_review = parsed.get('review_id')
    review_id = raw_review if isinstance(raw_review, int) and not isinstance(raw_review, bool) else None
    identity = conn.execute(
        'INSERT INTO source_association_events('
        'entry_id,recording_id,previous_recording_id,source,review_id,changed_at'
        ') VALUES (?,?,?,?,?,?)',
        (entry_id, recording, previous, source, review_id, at),
    ).lastrowid
    if parsed and not (review_id is not None and parsed == {'review_id': review_id}):
        doc = dict(REDIRECTS.read(conn, f'association-events:{entry_id}') or {})
        doc[str(identity)] = parsed
        REDIRECTS.write(conn, f'association-events:{entry_id}', doc)
    return int(identity)


def admit(conn, video, recording, at):
    if conn.execute(
        'SELECT 1 FROM track_sources s WHERE s.video_id=? '
        'AND NOT EXISTS (SELECT 1 FROM source_association_events e WHERE e.entry_id=s.id)',
        (video,),
    ).fetchone():
        append(conn, video, recording, None, 'new_youtube_source', {}, at)


def pending(conn, video):
    row = conn.execute(
        'SELECT association_work_id, association_work_steps FROM track_sources '
        'WHERE video_id=? AND association_work_id IS NOT NULL',
        (video,),
    ).fetchone()
    if row is None:
        return None
    work_id, steps = row[0], row[1]
    plan = WORKERS.read(conn, f'association-plan:{work_id}')
    if plan is None:
        raise RuntimeError(f'Missing association recovery plan for work {work_id}')
    return {
        'plan_json': json.dumps(plan, sort_keys=True),
        **{step: int(bool(steps & bit)) for step, bit in STEP_BITS.items()},
    }


def save(conn, video, identity, plan):
    changed = conn.execute(
        'UPDATE track_sources SET association_work_id=?, association_work_steps=0 '
        'WHERE video_id=? AND association_work_id IS NULL AND EXISTS('
        'SELECT 1 FROM source_association_events e WHERE e.entry_id=track_sources.id AND e.id=?)',
        (identity, video, identity),
    ).rowcount
    if changed != 1:
        raise ValueError('Recording correction already has a plan or belongs to another YouTube source')
    document = json.loads(plan) if isinstance(plan, str) else plan
    WORKERS.write(conn, f'association-plan:{identity}', document)


def finish(conn, identity):
    conn.execute(
        'UPDATE track_sources SET association_work_id=NULL, association_work_steps=0 '
        'WHERE association_work_id=?',
        (identity,),
    )
    WORKERS.clear(conn, f'association-plan:{identity}')


def history(conn, video=None, *, entry_id=None):
    if entry_id is None:
        row = conn.execute('SELECT id FROM track_sources WHERE video_id=?', (video,)).fetchone()
        if row is None:
            return []
        entry_id = row[0]
    rows = conn.execute(
        'SELECT id,recording_id,previous_recording_id,source,review_id,changed_at '
        'FROM source_association_events WHERE entry_id=? ORDER BY id',
        (entry_id,),
    ).fetchall()
    if not rows:
        return []
    proofs = REDIRECTS.read(conn, f'association-events:{entry_id}') or {}
    events = []
    for row in rows:
        ev = proofs.get(str(row['id']))
        if ev is None:
            ev = {'review_id': row['review_id']} if row['review_id'] is not None else {}
        events.append({
            'id': row['id'],
            'recording_id': row['recording_id'],
            'previous_recording_id': row['previous_recording_id'],
            'source': row['source'],
            'review_id': row['review_id'],
            'evidence': ev,
            'changed_at': row['changed_at'],
        })
    return events
