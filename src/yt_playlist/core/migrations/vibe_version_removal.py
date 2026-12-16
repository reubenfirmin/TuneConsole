"""Allow label-free scores without converting historical files at startup."""
import re

from .. import destination_schema
from ..schema_contract import MigrationError

NAME = 'vibe_version_removal'
LABELS = {'measurements': 'model_version_id', 'predictions': 'policy_version_id',
          'recording_vibes': 'inputs_version_id'}
RETIRED = {'vibe_predictions', 'vibe_predictions_insert',
           'vibe_recording_fits', 'vibe_recording_fits_insert'}
INDEX = 'ix_measurements_recording_input'
LABEL_INDEXES = {f'ix_{table}_retired_label':
    f'CREATE INDEX ix_{table}_retired_label ON {table}({label},'
    + ('recording_id,vibe' if table == 'recording_vibes' else 'id')
    + f') WHERE {label} IS NOT NULL' for table, label in LABELS.items()}
_OBJECT = re.compile(r'CREATE (?:UNIQUE )?(?:TABLE|VIEW|TRIGGER|INDEX) ["`]?([^\s("`]+)')
MEASUREMENT_GUARD = (
    "CREATE TRIGGER measurements_immutable BEFORE UPDATE ON measurements WHEN "
    "OLD.used_by_model<>0 OR NEW.used_by_model<>1 OR NEW.id IS NOT OLD.id OR "
    "NEW.recording_id IS NOT OLD.recording_id OR NEW.vibe IS NOT OLD.vibe OR "
    "NEW.score IS NOT OLD.score OR NEW.support IS NOT OLD.support OR NEW.source IS NOT OLD.source OR "
    "NEW.input_digest IS NOT OLD.input_digest OR NEW.measured_at IS NOT OLD.measured_at "
    "BEGIN SELECT RAISE(ABORT,'Vibe calculations are immutable'); END")
PROVIDER_SCORE = "CASE e.type WHEN 'array' THEN e.value->>0 ELSE e.value END"


def grooming(statements):
    """Retain optional old fields until their scores have been reprocessed."""
    result = []
    for sql in statements:
        name = _OBJECT.match(sql).group(1)
        if name in LABELS and LABELS[name] not in sql:
            following = {'measurements': 'input_digest TEXT', 'predictions': 'predicted_at REAL',
                         'recording_vibes': 'artist_key TEXT'}[name]
            sql = sql.replace(following, LABELS[name] + ' INTEGER REFERENCES vibe_versions(id),' + following, 1)
        elif name == 'measurements_immutable':
            # Clearing a retired label changes no numerical calculation, even
            # when a historical model retains that original measurement.
            sql = MEASUREMENT_GUARD.replace(
                'OLD.used_by_model<>0 OR NEW.used_by_model<>1',
                '((OLD.used_by_model<>0 OR NEW.used_by_model<>1) AND NOT '
                '(OLD.model_version_id IS NOT NULL AND NEW.model_version_id IS NULL '
                'AND NEW.used_by_model IS OLD.used_by_model))')
            sql = sql.replace(' OR NEW.input_digest',
                ' OR (NEW.model_version_id IS NOT OLD.model_version_id AND NEW.model_version_id IS NOT NULL) '
                'OR NEW.input_digest', 1)
        elif name == 'served_vibe_fits':
            sql = sql.replace('e.key,e.value,1.0', f'e.key,{PROVIDER_SCORE},1.0')
        result.append(sql)
    present = {_OBJECT.match(sql).group(1) for sql in result}
    result.extend(sql for sql in destination_schema.release_definition()['statements']
                  if _OBJECT.match(sql).group(1) in {'vibe_versions', 'vibe_versions_immutable'} - present)
    result.extend(sql for name, sql in LABEL_INDEXES.items() if name not in present)
    return tuple(result)


def predecessor(statements):
    """Describe the installed predecessor only inside the upgrade path."""
    result = []
    for sql in statements:
        name = _OBJECT.match(sql).group(1)
        if name == INDEX or name in LABEL_INDEXES:
            continue
        if name in LABELS:
            label = LABELS[name]
            sql = sql.replace(label + ' INTEGER REFERENCES', label + ' INTEGER NOT NULL REFERENCES')
            column = label + ' INTEGER NOT NULL REFERENCES vibe_versions(id),'
            following = {'measurements': 'input_digest TEXT', 'predictions': 'predicted_at REAL',
                         'recording_vibes': 'artist_key TEXT'}[name]
            if label not in sql:
                sql = sql.replace(following, column + following, 1)
            if name == 'measurements':
                sql = sql.replace('UNIQUE(id,recording_id,vibe)',
                    'UNIQUE(recording_id,vibe,model_version_id,input_digest),UNIQUE(id,recording_id,vibe)')
        elif name == 'measurements_immutable':
            sql = MEASUREMENT_GUARD.replace(' OR NEW.input_digest',
                ' OR NEW.model_version_id IS NOT OLD.model_version_id OR NEW.input_digest', 1)
        elif name == 'predictions_immutable' and 'policy_version_id' not in sql:
            sql = sql.replace('lineage_complete,predicted_at', 'lineage_complete,policy_version_id,predicted_at')
        elif name == 'served_vibe_fits' and 'inputs_version' not in sql:
            sql = sql.replace('prediction_id,artist_key', 'prediction_id,inputs_version,artist_key')
            sql = sql.replace('score DESC', 'inputs_version DESC,score DESC')
            sql = sql.replace('FROM recording_vibes WHERE', 'FROM vibe_recording_fits WHERE')
            sql = sql.replace(PROVIDER_SCORE, 'e.value->>0')
            sql = sql.replace('e.key,e.value,1.0', 'e.key,e.value->>0,1.0')
            sql = sql.replace("NULL,NULL,\n           NULL,NULL,NULL,NULL",
                              "NULL,NULL,\n           e.value->>1,NULL,NULL,NULL,NULL")
        result.append(sql)
    present = {_OBJECT.match(sql).group(1) for sql in result}
    result.extend(sql for sql in destination_schema.release_definition()['statements']
                  if _OBJECT.match(sql).group(1) in (RETIRED | {'vibe_versions', 'vibe_versions_immutable'}) - present)
    return tuple(result)


def without_labels(statements):
    """Admit a database that already completed the earlier C285 cutover."""
    result = []
    for sql in statements:
        name = _OBJECT.match(sql).group(1)
        if name in {'vibe_versions', 'vibe_versions_immutable'} or name in LABEL_INDEXES:
            continue
        if name in LABELS:
            sql = sql.replace(LABELS[name] + ' INTEGER REFERENCES vibe_versions(id),', '')
        elif name == 'measurements_immutable':
            sql = MEASUREMENT_GUARD
        elif name == 'served_vibe_fits':
            sql = sql.replace(PROVIDER_SCORE, 'e.value')
        result.append(sql)
    return tuple(result)


def install(conn, _context):
    from .optimize_schema_views import predecessor as before_view_optimization
    from .remove_vibe_calculation_guards import predecessor as before_calculation_guard_removal
    from .retire_vibe_intervals import predecessor as before_interval_retirement
    from .remove_vibe_artist_snapshots import predecessor as before_artist_snapshot_removal
    statements = grooming(before_view_optimization(before_calculation_guard_removal(
        before_interval_retirement(before_artist_snapshot_removal(
            destination_schema.definition()['destination_statements'])))))
    destination = {_OBJECT.match(sql).group(1): sql for sql in statements}
    objects = conn.execute("SELECT type,name,sql FROM sqlite_schema "
        "WHERE type IN ('view','trigger') AND sql IS NOT NULL ORDER BY type,name").fetchall()
    for kind, name, _sql in objects:
        conn.execute(f'DROP {kind} "{name}"')
    sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='predictions'").fetchone()
    indexes = conn.execute("SELECT name,sql FROM sqlite_schema WHERE type='index' AND sql IS NOT NULL "
                          "AND tbl_name IN ('measurements','predictions','recording_vibes')").fetchall()
    for table in LABELS:
        declaration = destination[table]
        start = declaration.index('(')
        conn.execute(f'CREATE TABLE "__new_{table}" ' + declaration[start:])
        columns = ','.join('"' + row[1] + '"' for row in conn.execute(f'PRAGMA table_xinfo("{table}")')
                           if row[6] == 0)
        conn.execute(f'INSERT INTO "__new_{table}" ({columns}) SELECT {columns} FROM "{table}"')
        conn.execute(f'DROP TABLE "{table}"')
        conn.execute(f'ALTER TABLE "__new_{table}" RENAME TO "{table}"')
    if sequence:
        conn.execute("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name='predictions'", (sequence[0],))
    for name, sql in indexes:
        conn.execute(destination.get(name, sql))
    conn.execute(destination[INDEX])
    for name in LABEL_INDEXES:
        conn.execute(destination[name])
    owned = {'measurements_immutable', 'predictions_immutable', 'served_vibe_fits'}
    for _kind, name, sql in reversed(objects):
        if name not in RETIRED:
            conn.execute(destination[name] if name in owned else sql)
    if conn.execute('PRAGMA foreign_key_check').fetchone():
        raise MigrationError('Removing Vibe score versions changed evidence references')


def validate(conn):
    for table, label in LABELS.items():
        for row in conn.execute(f'PRAGMA table_info("{table}")'):
            if row[1] == label and row[3]:
                raise MigrationError('Vibe scores still require a retired label')
