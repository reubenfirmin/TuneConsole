"""Retire Bayesian fit checkpoints; refresh estimates through the existing queue."""

NAME = 'vibe_evidence_confidence'


def install(conn, _context):
    # Historical prediction receipts still own their archived model bytes.
    columns = {row[1] for row in conn.execute('PRAGMA table_info(vibe_definitions)')}
    if 'joint_outcome' in columns:
        conn.execute('UPDATE vibe_definitions SET joint_head=NULL,joint_outcome=NULL '
                     'WHERE joint_head IS NOT NULL OR joint_outcome IS NOT NULL')
    else:
        conn.execute('UPDATE vibe_definitions SET joint_head=NULL WHERE joint_head IS NOT NULL')
    active = conn.execute("SELECT cursor FROM rec_vibe_pending WHERE group_key='*'").fetchone()
    conn.execute('INSERT OR IGNORE INTO rec_vibe_pending(group_key) VALUES (?)',
                 ('*next' if active and active[0] else '*',))


def validate(conn):
    # Preparation is resumable and does not block normal reads or new evidence.
    # An empty checkpoint is not a claim that the queued refresh has finished.
    pass
