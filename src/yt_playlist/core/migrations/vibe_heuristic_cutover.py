"""Refresh saved Vibe estimates and count every pre-audio forecast revision."""

from ..schema_contract import MigrationError

NAME = 'vibe_heuristic_cutover'

TRIGGERS = {
    'vibe_accuracy_prediction_insert':
        "AFTER INSERT ON predictions WHEN NEW.predicted_at IS NOT NULL",
    'vibe_accuracy_prediction_delete':
        "AFTER DELETE ON predictions WHEN OLD.predicted_at IS NOT NULL",
}


def install(conn, _context):
    for name, timing in TRIGGERS.items():
        conn.execute(f'DROP TRIGGER IF EXISTS {name}')
        conn.execute(f'CREATE TRIGGER {name} {timing} BEGIN '
                     'UPDATE rec_vibe_pending SET accuracy_revision=accuracy_revision+1 WHERE position=0; END')
    # Fit outcomes are worker checkpoints for the retired model. Old heads
    # remain readable so historical prediction receipts keep their evidence.
    if 'joint_outcome' in {row[1] for row in conn.execute('PRAGMA table_info(vibe_definitions)')}:
        conn.execute('UPDATE vibe_definitions SET joint_outcome=NULL WHERE joint_outcome IS NOT NULL')
    # The old estimator scheduled exact artist/genre cohort fanout. The v2
    # artist dispatcher and full sweep supersede those queued pages.
    conn.execute("DELETE FROM rec_vibe_pending WHERE substr(group_key,1,1)='['")
    # Every current estimate must be reconsidered under the v2 recipe. The
    # existing cursor keeps the work bounded and resumes it after restart.
    active = conn.execute("SELECT cursor FROM rec_vibe_pending WHERE group_key='*'").fetchone()
    conn.execute('INSERT OR IGNORE INTO rec_vibe_pending(group_key) VALUES (?)',
                 ('*next' if active and active[0] else '*',))


def validate(conn):
    if conn.execute("SELECT 1 FROM schema_changes WHERE name='remove_vibe_accuracy_triggers'").fetchone():
        return
    for name in TRIGGERS:
        row = conn.execute("SELECT sql FROM sqlite_schema WHERE type='trigger' AND name=?", (name,)).fetchone()
        if row is None or 'model_generation' in row[0]:
            raise MigrationError('Vibe forecast revision trigger is missing')
