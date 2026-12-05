"""SQLite checkpoints for independently committed recording-association steps."""

STEPS = ('assigned', 'discovery', 'keys', 'redirected', 'model')
MARKER = 'ix_recording_association_unfinished'
SERIAL = 'recording_association_serial'
PENDING_ID = "association_work->>'id'"
PENDING = f'association_work IS NOT NULL AND {PENDING_ID}=?'

def complete(conn, association, step):
    if association is None:
        return
    if step not in STEPS or not conn.in_transaction:
        raise ValueError('Association step requires its owning write unit')
    conn.execute(f"UPDATE track_sources SET association_work=json_set(association_work,'$.{step}',1) WHERE {PENDING}",
                 (association,))


def append(conn, video, recording, previous, source, evidence, at):
    if not conn.in_transaction:
        raise RuntimeError('Recording association history requires an outer transaction')
    identity = conn.execute("UPDATE settings SET value=CAST(value AS INTEGER)+1 WHERE key=? RETURNING value",
                            (SERIAL,)).fetchone()[0]
    changed = conn.execute("UPDATE track_sources SET association_history=json_insert(association_history,'$[#]',"
                           "json_array(:id,:recording,:previous,:source,:evidence,"
                           "json(CASE WHEN :at IS NOT NULL THEN printf('%!.26g',:at) END))) WHERE video_id=:video",
                           dict(id=int(identity), recording=recording, previous=previous, source=source,
                                evidence=evidence, at=at, video=video)).rowcount
    if changed != 1:
        raise ValueError('Unknown recording association YouTube source')
    return int(identity)


def admit(conn, video, recording, at):
    if conn.execute("SELECT 1 FROM track_sources WHERE video_id=? AND association_history='[]'", (video,)).fetchone():
        append(conn, video, recording, None, 'new_youtube_source', '{}', at)


def pending(conn, video):
    columns = ','.join(f"COALESCE(association_work->>'{step}',0) AS {step}" for step in STEPS)
    row = conn.execute(f"SELECT association_work->>'plan_json' AS plan_json,{columns} FROM track_sources "
                       'WHERE video_id=? AND association_work IS NOT NULL', (video,)).fetchone()
    return dict(row) if row else None


def save(conn, video, identity, plan):
    changed = conn.execute("UPDATE track_sources SET association_work=json_object('id',?,'plan_json',?) "
        'WHERE video_id=? AND association_work IS NULL AND EXISTS('
        'SELECT 1 FROM json_each(association_history) h WHERE h.value->>0=?)',
        (identity, plan, video, identity)).rowcount
    if changed != 1:
        raise ValueError('Recording correction already has a plan or belongs to another YouTube source')


def finish(conn, identity):
    conn.execute(f'UPDATE track_sources SET association_work=NULL WHERE {PENDING}', (identity,))
