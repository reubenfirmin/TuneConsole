"""Retire SQL metadata evidence after its compact runtime files are published."""

import re

from yt_playlist.core import metadata_values
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import catalog_metadata, recording_metadata

from . import metadata_runtime_cutover


NAME = 'retire_metadata_evidence'
OLD_TABLES = ('provider_attempts', 'native_metadata_observations',
              'metadata_observations', 'metadata_deliveries')
OLD_VIEWS = ('enrichment_log', 'metadata_decisions', 'metadata_delivery_locations')
REMOVED_COLUMNS = {
    'artist_credit_observations': {'metadata_delivery_id', 'metadata_bound'},
    'collection_file_writes': {'delivery_id'},
    'enrichment_provider_state': {'credit_delivery_id', 'field_links'},
    'rec_musical_sources': {'selected_observations'},
    'recording_identifiers': {'delivery_id', 'observation_id'},
    'track_sources': {'choice_observations'},
}
REPLACED_TRIGGERS = {
    'recording_metadata_corrections_refresh', 'recording_metadata_entry_moved',
    'recording_metadata_entry_removed', 'recording_metadata_entry_values',
    'recording_metadata_provider_values', 'track_source_metadata_insert',
    'track_source_metadata_update', 'track_source_metadata_choice_refresh',
    'track_source_runtime_choice_refresh',
}
OLD_REFERENCES = re.compile(r'\b(?:metadata_deliveries|metadata_observations|'
    r'native_metadata_observations|provider_attempts|choice_observations|'
    r'selected_observations|credit_delivery_id|field_links|metadata_bound|'
    r'metadata_delivery_id|candidate_positions|legacy_record_id)\b')


def _clauses(sql):
    """Split a CREATE TABLE body without splitting nested CHECK or JSON strings."""
    start = sql.index('(') + 1
    depth, quote, part = 0, None, start
    for pos in range(start, len(sql)):
        char = sql[pos]
        if quote:
            if char == quote:
                if pos + 1 < len(sql) and sql[pos + 1] == quote:
                    continue
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == '(':
            depth += 1
        elif char == ')':
            if depth == 0:
                yield sql[part:pos].strip()
                return
            depth -= 1
        elif char == ',' and depth == 0:
            yield sql[part:pos].strip()
            part = pos + 1
    raise MigrationError('Invalid metadata table declaration')


def _rebuild(conn, table, removed, *, added=None):
    original = conn.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone()[0]
    clauses = []
    for clause in _clauses(original):
        name = clause.split(None, 1)[0].strip('"').lower()
        if name not in removed:
            clauses.append(clause)
    if table == 'artist_credit_observations':
        clauses = [clause.replace(' AND metadata_delivery_id IS NULL', '') for clause in clauses]
    if added:
        position = next((index for index, clause in enumerate(clauses)
                         if clause.lstrip().upper().startswith(('PRIMARY KEY', 'FOREIGN KEY', 'UNIQUE(', 'CHECK('))),
                        len(clauses))
        clauses[position:position] = [declaration for declaration, _ in added.values()]
    declaration = f'CREATE TABLE "__new_{table}" (' + ','.join(clauses) + ')'
    retained = [row[1] for row in conn.execute(f'PRAGMA table_xinfo("{table}")')
                if row[6] == 0 and row[1] not in removed]
    objects = conn.execute("SELECT type,name,sql FROM sqlite_schema WHERE tbl_name=? AND type IN ('index','trigger') "
                           "AND sql IS NOT NULL ORDER BY type,name", (table,)).fetchall()
    conn.execute(declaration)
    selected = retained[:]
    if added:
        retained.extend(added)
        selected.extend(expression for _, expression in added.values())
    conn.execute(f'INSERT INTO "__new_{table}" ({",".join(retained)}) '
                 f'SELECT {",".join(selected)} FROM "{table}"')
    conn.execute(f'DROP TABLE "{table}"')
    conn.execute(f'ALTER TABLE "__new_{table}" RENAME TO "{table}"')
    for kind, name, statement in objects:
        if (name not in REPLACED_TRIGGERS and not OLD_REFERENCES.search(statement)
                and not any(re.search(r'\b' + column + r'\b', statement) for column in removed)):
            conn.execute(statement)


def _conflicts(conn):
    fields = ','.join(f"'{name}'" for name in (
        'genre', 'bpm', 'energy', 'danceability', 'mb_recording_id', 'music_key',
        'music_scale', 'mood_happy', 'mood_sad', 'mood_relaxed', 'mood_acoustic',
        'instrumental', 'title', 'artist', 'orig_title', 'orig_artist', 'album',
        'duration_s', 'available', 'video_type', 'artist_browse_id',
        'album_browse_id', 'thumbnail', 'mb_year', 'loudness',
        'dynamic_complexity', 'popularity', 'gain', 'label'))
    conn.execute('''CREATE TABLE __new_metadata_conflicts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        entry_id INTEGER REFERENCES track_sources(id),
        recording_id INTEGER REFERENCES recordings(id),
        field_scope TEXT NOT NULL CHECK(field_scope IN ('recording','release','item')),
        field TEXT NOT NULL CHECK(field IN (''' + fields + ''')),
        status TEXT NOT NULL CHECK(status IN ('unresolved','user_resolved','provider_converged')),
        updated_at REAL,
        runtime_id INTEGER NOT NULL UNIQUE,
        runtime_revision INTEGER NOT NULL CHECK(runtime_revision>0),
        CHECK((field_scope='recording' AND entry_id IS NULL AND recording_id IS NOT NULL)
           OR (field_scope IN ('release','item') AND entry_id IS NOT NULL AND recording_id IS NULL))
    )''')
    conn.execute('''INSERT INTO __new_metadata_conflicts
        (id,entry_id,recording_id,field_scope,field,status,updated_at,runtime_id,runtime_revision)
        SELECT id,entry_id,recording_id,field_scope,field,status,updated_at,runtime_id,runtime_revision
        FROM metadata_conflicts''')
    conn.execute('DROP TABLE metadata_conflicts')
    conn.execute('ALTER TABLE __new_metadata_conflicts RENAME TO metadata_conflicts')
    conn.execute('CREATE UNIQUE INDEX ix_runtime_conflict_entry ON metadata_conflicts(entry_id,field) '
                 'WHERE entry_id IS NOT NULL')
    conn.execute('CREATE UNIQUE INDEX ix_runtime_conflict_recording ON metadata_conflicts(recording_id,field) '
                 'WHERE recording_id IS NOT NULL')
    conn.execute('''CREATE TRIGGER immutable_metadata_conflict_subject
        BEFORE UPDATE OF entry_id,recording_id,field_scope,field,runtime_id ON metadata_conflicts
        BEGIN SELECT RAISE(ABORT,'Metadata conflict subject is immutable'); END''')


def _legacy_source_refresh(entry):
    values = catalog_metadata._refresh_values().replace('NEW.id', entry).replace(
        'NEW.video_id', f'(SELECT video_id FROM track_sources WHERE id={entry})'
    )
    return f"UPDATE track_sources SET ({','.join(metadata_values.SOURCE_COLUMNS)})=({values}) WHERE id={entry};"


def _legacy_source_guards():
    raw = ','.join((*metadata_values.ITEM_FIELDS, 'video_id'))
    changed = ' OR '.join(f'OLD.{field} IS NOT NEW.{field}' for field in (*metadata_values.ITEM_FIELDS, 'video_id'))
    yield f'CREATE TRIGGER track_source_metadata_insert AFTER INSERT ON track_sources BEGIN {_legacy_source_refresh("NEW.id")} END'
    yield (
        f'CREATE TRIGGER track_source_metadata_update AFTER UPDATE OF {raw} ON track_sources '
        f'WHEN {changed} BEGIN {_legacy_source_refresh("NEW.id")} END'
    )
    yield (
        'CREATE TRIGGER track_source_runtime_choice_refresh AFTER UPDATE OF '
        'runtime_metadata_choices ON track_sources WHEN NEW.runtime_metadata_choices '
        'IS NOT OLD.runtime_metadata_choices BEGIN ' + _legacy_source_refresh('NEW.id') + ' END'
    )


def _legacy_recording_refresh(target):
    fields = ','.join(f"'{field}'" for field in recording_metadata.CANONICAL_FIELDS)
    codes = ','.join(str(catalog_metadata.CODES[field]) for field in recording_metadata.CANONICAL_FIELDS)
    field_names = ' '.join(
        f"WHEN {catalog_metadata.CODES[field]} THEN '{field}'" for field in recording_metadata.CANONICAL_FIELDS
    )
    choice_inputs = f'''
        current_choices AS (
            SELECT field,value,genre_key,operation FROM (
                SELECT event.value->>2 AS field,CASE json_type(event.value->5) WHEN 'object' THEN unhex((event.value->5)->>'hex') ELSE event.value->>5 END AS value,
                event.value->>6 AS genre_key,event.value->>4 AS operation,
                ROW_NUMBER() OVER (PARTITION BY event.value->>2 ORDER BY event.value->>0 DESC) AS priority
            FROM json_each(recordings.metadata_corrections) event WHERE (event.value->>2) IN ({fields})
            ) WHERE priority=1
        ), installed_choices AS (
            SELECT CASE c.field {field_names} END AS field,
                   COALESCE(c.number_value,c.text_value) AS value, c.genre_key,
                   c.id AS sequence
            FROM track_sources s JOIN current_runtime_choices c ON c.entry_id=s.id
            WHERE s.recording_id=recordings.id AND c.kind<>0 AND c.field IN ({codes})
              AND (s.metadata_corrected_fields->>CASE c.field {field_names} END) IS NULL
        ), choices AS (
            SELECT field,value,genre_key FROM current_choices WHERE operation<>'reset'
            UNION ALL
            SELECT field,value,genre_key FROM (
                SELECT h.*,ROW_NUMBER() OVER (PARTITION BY h.field ORDER BY h.sequence DESC) AS priority
                FROM installed_choices h WHERE NOT EXISTS(SELECT 1 FROM current_choices a WHERE a.field=h.field)
            ) WHERE priority=1
        )'''
    aggregates, values = catalog_metadata._resolved_values(None)
    first_source = 'SELECT id,title,artist FROM track_sources WHERE recording_id=recordings.id ORDER BY id LIMIT 1'
    return f'''UPDATE recordings SET ({','.join(recording_metadata.CANONICAL_COLUMNS)})=(
        WITH first_source AS ({first_source}), {choice_inputs},
        canonical AS (SELECT {aggregates} FROM choices)
        SELECT {values} FROM canonical c LEFT JOIN first_source first ON 1
    ) WHERE id IN ({target});'''


def _legacy_recording_triggers():
    def trigger(name, event, table, statements, when=''):
        return name, f'CREATE TRIGGER {name} AFTER {event} ON {table} {when} BEGIN {statements} END'

    def credits_sql(target):
        return '; '.join(recording_metadata._refresh_credits(target, 'track_sources')) + ';'

    yield trigger(
        'recording_metadata_entry_values',
        'UPDATE OF ' + ','.join(metadata_values.SOURCE_COLUMNS),
        'track_sources',
        _legacy_recording_refresh('NEW.recording_id'),
    )
    provider_fields = (
        'title', 'artist', 'genre_key', 'unresolved_genre',
        *(field for field in metadata_values.RECORDING_FIELDS if field != 'genre'),
    )
    yield trigger(
        'recording_metadata_provider_values',
        'UPDATE OF ' + ','.join(provider_fields),
        'recordings',
        _legacy_recording_refresh('NEW.id'),
    )
    yield trigger(
        'recording_metadata_entry_moved',
        'UPDATE OF recording_id',
        'track_sources',
        _legacy_recording_refresh('OLD.recording_id, NEW.recording_id')
        + credits_sql('OLD.recording_id, NEW.recording_id'),
        'WHEN OLD.recording_id IS NOT NEW.recording_id',
    )
    yield trigger(
        'recording_metadata_entry_removed',
        'DELETE',
        'track_sources',
        _legacy_recording_refresh('OLD.recording_id') + credits_sql('OLD.recording_id'),
    )


def _selection_guards(conn):
    from yt_playlist.repos import metadata_selections
    for scope, table in (('recording', 'recordings'), ('entry', 'track_sources')):
        fields = metadata_selections.fields_sql(scope)
        conn.execute(f'''CREATE TRIGGER metadata_selections_valid_{table}
            BEFORE UPDATE OF metadata_selections ON {table}
            WHEN NEW.metadata_selections IS NOT OLD.metadata_selections AND EXISTS (
                SELECT 1 FROM json_each(NEW.metadata_selections) choice
                WHERE choice.key NOT IN ({fields}) OR choice.type IS NOT 'array'
                   OR json_array_length(choice.value)<>5
                   OR choice.value->>'$[0]' IS NOT NULL OR choice.value->>'$[1]' IS NOT NULL
                   OR choice.value->>'$[2]' IS NOT NULL OR choice.value->>'$[3]' IS NOT NULL
                   OR NOT EXISTS (SELECT 1 FROM enrichment_provider_config p
                       WHERE p.metadata_provider_id=choice.value->>'$[4]')
            ) BEGIN SELECT RAISE(ABORT,'Invalid metadata selection for this subject'); END''')


def install(conn, _context):
    if not conn.execute("SELECT 1 FROM settings WHERE key='metadata_runtime_active' AND value='1'").fetchone():
        raise MigrationError('Metadata files must be active before retiring SQL evidence')
    metadata_runtime_cutover.native_extra_scopes(conn)
    conn.execute('PRAGMA defer_foreign_keys=ON')
    # SQLite reparses every surviving view and trigger when a table is renamed.
    # Save their definitions and restore only the live owners after rebuilding.
    views = conn.execute("SELECT name,sql FROM sqlite_schema WHERE type='view'").fetchall()
    triggers = conn.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger'").fetchall()
    for name, _ in triggers:
        conn.execute(f'DROP TRIGGER "{name}"')
    for name, _ in views:
        conn.execute(f'DROP VIEW "{name}"')
    metadata_runtime_cutover.archive_history(conn)
    conn.execute('UPDATE artist_credit_observations SET delivery_key=(' 
                 'SELECT delivery_key FROM metadata_deliveries WHERE id=metadata_delivery_id) '
                 'WHERE metadata_delivery_id IS NOT NULL AND delivery_key IS NULL')
    conn.execute('DELETE FROM collection_file_writes WHERE kind=\'metadata-delivery\'')
    for table, removed in REMOVED_COLUMNS.items():
        extra = ({'delivery_key': ('delivery_key TEXT',
            'COALESCE((SELECT d.delivery_key FROM metadata_deliveries d WHERE d.id=delivery_id),'
            '(SELECT d.delivery_key FROM metadata_observations o '
            'JOIN metadata_deliveries d ON d.id=o.delivery_id WHERE o.id=observation_id))')}
            if table == 'recording_identifiers' else None)
        _rebuild(conn, table, removed, added=extra)
    _conflicts(conn)
    for table in OLD_TABLES:
        conn.execute(f'DROP TABLE {table}')
    for name, sql in views:
        if name not in OLD_VIEWS:
            conn.execute(sql)
    for name, sql in triggers:
        if name not in REPLACED_TRIGGERS and not OLD_REFERENCES.search(sql) and name not in (
                'immutable_metadata_conflict_subject', 'metadata_selections_valid_recordings',
                'metadata_selections_valid_track_sources'):
            if name in ('collection_file_contract_insert', 'collection_file_contract_update'):
                old = "('alternatives','native','choices','conflicts')"
                if old not in sql:
                    raise MigrationError('Metadata file contract cannot retain converted history')
                sql = sql.replace(old, "('alternatives','native','choices','conflicts','history')")
            conn.execute(sql)
    _selection_guards(conn)
    for statement in _legacy_source_guards():
        conn.execute(statement)
    for name, statement in _legacy_recording_triggers():
        if name in REPLACED_TRIGGERS:
            conn.execute(statement)
    canonical = ','.join(f"'{field}'" for field in recording_metadata.CANONICAL_FIELDS)
    conn.execute('CREATE TRIGGER recording_metadata_corrections_refresh AFTER UPDATE OF '
                 'metadata_corrections ON recordings WHEN NEW.metadata_corrections IS NOT '
                 'OLD.metadata_corrections AND (NEW.metadata_corrections->\'$[#-1]\')->>2 IN ('
                 + canonical + ') BEGIN ' + _legacy_recording_refresh('NEW.id') + ' END')
    if conn.execute('PRAGMA foreign_key_check').fetchone():
        raise MigrationError('Metadata retirement left an invalid foreign key')


def validate(conn):
    for table in OLD_TABLES:
        if conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone():
            raise MigrationError(f'Retired metadata table remains: {table}')
