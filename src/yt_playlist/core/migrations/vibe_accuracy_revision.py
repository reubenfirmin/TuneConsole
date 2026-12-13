"""Track only evidence that can change retained Vibe accuracy comparisons."""
from ..schema_contract import MigrationError
from ..vibe_model_files import FILE_KIND

NAME = 'vibe_accuracy_revision'
COLUMN = ('accuracy_revision INTEGER NOT NULL DEFAULT 0 '
          "CHECK(typeof(accuracy_revision)='integer' AND accuracy_revision>=0)")
TRIGGERS = {
    'vibe_accuracy_prediction_insert': "AFTER INSERT ON predictions WHEN NEW.model_generation IS NOT NULL AND NEW.predicted_at IS NOT NULL",
    'vibe_accuracy_prediction_delete': "AFTER DELETE ON predictions WHEN OLD.model_generation IS NOT NULL AND OLD.predicted_at IS NOT NULL",
    'vibe_accuracy_prediction_generation': "AFTER UPDATE OF model_generation ON predictions WHEN NEW.model_generation IS NOT OLD.model_generation",
    'vibe_accuracy_audio_insert': "AFTER INSERT ON measurements WHEN NEW.source='audio_measurement'",
    'vibe_accuracy_audio_delete': "AFTER DELETE ON measurements WHEN OLD.source='audio_measurement'",
    'vibe_accuracy_model_insert': f"AFTER INSERT ON collection_file_writes WHEN NEW.kind='{FILE_KIND}'",
    'vibe_accuracy_model_delete': f"AFTER DELETE ON collection_file_writes WHEN OLD.kind='{FILE_KIND}'",
    'vibe_accuracy_model_ready': f"AFTER UPDATE OF file_status ON collection_file_writes WHEN NEW.kind='{FILE_KIND}' AND NEW.file_status IS NOT OLD.file_status",
    'vibe_accuracy_head': "AFTER UPDATE OF joint_head,joint_outcome ON vibe_definitions WHEN NEW.joint_head IS NOT OLD.joint_head OR NEW.joint_outcome IS NOT OLD.joint_outcome",
}


def statement(name, event):
    return (f'CREATE TRIGGER {name} {event} BEGIN UPDATE rec_vibe_pending '
            'SET accuracy_revision=accuracy_revision+1 WHERE position=0; END')


def install(conn, _context):
    conn.execute(f'ALTER TABLE rec_vibe_pending ADD COLUMN {COLUMN}')
    for name, event in TRIGGERS.items():
        conn.execute(statement(name, event))


def validate(conn):
    columns = {row[1] for row in conn.execute('PRAGMA table_info(rec_vibe_pending)')}
    if 'accuracy_revision' not in columns:
        raise MigrationError('Vibe accuracy evidence revision is missing')
    if conn.execute("SELECT 1 FROM schema_changes WHERE name='remove_vibe_accuracy_triggers'").fetchone():
        return
    replaced = conn.execute('SELECT 1 FROM schema_changes WHERE version=271').fetchone() is not None
    dropped = conn.execute("SELECT 1 FROM schema_changes WHERE name='drop_dead_schema_columns'").fetchone() is not None
    for name, event in TRIGGERS.items():
        if replaced and name in ('vibe_accuracy_prediction_insert', 'vibe_accuracy_prediction_delete'):
            continue
        expected = (
            'CREATE TRIGGER vibe_accuracy_head AFTER UPDATE OF joint_head ON vibe_definitions '
            'WHEN NEW.joint_head IS NOT OLD.joint_head '
            'BEGIN UPDATE rec_vibe_pending SET accuracy_revision=accuracy_revision+1 WHERE position=0; END'
            if dropped and name == 'vibe_accuracy_head' else statement(name, event)
        )
        row = conn.execute('SELECT sql FROM sqlite_schema WHERE type=\'trigger\' AND name=?', (name,)).fetchone()
        if row is None or row[0] != expected:
            raise MigrationError('Vibe accuracy evidence trigger is missing: ' + name)
