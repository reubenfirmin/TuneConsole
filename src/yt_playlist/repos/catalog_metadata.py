"""Current source and recording metadata projection SQL."""
from yt_playlist.core import sqlite as sqlite3

from yt_playlist.core import metadata_values
from yt_playlist.core.metadata_values import RUNTIME_CODES as CODES, SOURCE_COLUMNS
from yt_playlist.core.sql import chunked, in_placeholders


FIELDS = (*metadata_values.ITEM_FIELDS, *metadata_values.RECORDING_FIELDS)
COLUMNS = {f'effective_{field}': metadata_values.column_type(field) for field in FIELDS if field != 'genre'}
COLUMNS.update(effective_genre_key='TEXT', effective_unresolved_genre='TEXT')

CANONICAL_FIELDS = metadata_values.CANONICAL_FIELDS
CANONICAL_COLUMNS = {
    **{f'effective_{field}': COLUMNS[f'effective_{field}']
       for field in CANONICAL_FIELDS if field != 'genre'},
    'effective_genre_key': 'TEXT',
    'effective_unresolved_genre': 'TEXT',
}
OVERRIDES = "'edit','resolve','reset'"
RUNTIME_CHOICES_VIEW = 'current_runtime_choices'


def _refresh_values():
    # Resolve choices on writes. Each choice contributes a presence bit, so a
    # selected null or blank survives updates to its underlying provider value.
    choices = f'''WITH choices AS (
        SELECT c.field, COALESCE(c.number_value,c.text_value) AS value, c.genre_key
        FROM {RUNTIME_CHOICES_VIEW} c WHERE c.entry_id=NEW.id AND c.kind<>0'''
    choices += '\n    ), chosen AS (SELECT '
    aggregate = []
    for field in FIELDS:
        code = CODES[field]
        aggregate.extend((f'MAX(field={code}) AS has_{field}', f'MAX(value) FILTER (WHERE field={code}) AS {field}'))
    aggregate.append(f"MAX(genre_key) FILTER (WHERE field={CODES['genre']}) AS genre_key")
    values = []
    for column in SOURCE_COLUMNS:
        field = column.removeprefix('effective_')
        if field == 'genre_key':
            values.append('CASE WHEN c.has_genre THEN c.genre_key ELSE r.genre_key END')
        elif field == 'unresolved_genre':
            values.append('CASE WHEN c.has_genre THEN CASE WHEN c.genre_key IS NULL THEN c.genre END ELSE r.unresolved_genre END')
        else:
            fallback = f'r.{field}' if field in metadata_values.RECORDING_FIELDS else f's.{field}'
            if field == 'available':
                fallback = f'CASE WHEN NEW.video_id IS NULL THEN 0 ELSE {fallback} END'
            values.append(f'CASE WHEN c.has_{field} THEN c.{field} ELSE {fallback} END')
    return (choices + ','.join(aggregate) + ' FROM choices) SELECT ' + ','.join(values)
            + ' FROM chosen c JOIN track_sources s ON s.id=NEW.id')


def _choice_inputs():
    fields = ','.join(f"'{field}'" for field in CANONICAL_FIELDS)
    codes = ','.join(str(CODES[field]) for field in CANONICAL_FIELDS)
    field_names = ' '.join(f"WHEN {CODES[field]} THEN '{field}'" for field in CANONICAL_FIELDS)
    corrections = f'''SELECT e.field,COALESCE(e.number_value,e.blob_value,e.text_value) AS value,
                e.genre_key,e.operation,
                ROW_NUMBER() OVER (PARTITION BY e.field ORDER BY e.id DESC) AS priority
            FROM recording_metadata_events e
            WHERE e.recording_id=recordings.id AND e.operation IN ({OVERRIDES})
              AND e.field IN ({fields})'''
    uncorrected = '(s.corrected_fields_mask & (1 << c.field)) = 0'
    return f'''
        current_choices AS (
            SELECT field,value,genre_key,operation FROM (
                {corrections}
            ) WHERE priority=1
        ), installed_choices AS (
            SELECT CASE c.field {field_names} END AS field,
                   COALESCE(c.number_value,c.text_value) AS value, c.genre_key,
                   c.id AS sequence
            FROM track_sources s JOIN {RUNTIME_CHOICES_VIEW} c ON c.entry_id=s.id
            WHERE s.recording_id=recordings.id AND c.kind<>0 AND c.field IN ({codes})
              AND {uncorrected}
        ), choices AS (
            SELECT field,value,genre_key FROM current_choices WHERE operation<>'reset'
            UNION ALL
            SELECT field,value,genre_key FROM (
                SELECT h.*,ROW_NUMBER() OVER (PARTITION BY h.field ORDER BY h.sequence DESC) AS priority
                FROM installed_choices h WHERE NOT EXISTS(SELECT 1 FROM current_choices a WHERE a.field=h.field)
            ) WHERE priority=1
        )'''


def _resolved_values(reset_field):
    aggregates = []
    values = []
    for field in CANONICAL_FIELDS:
        present = f"COUNT(*) FILTER (WHERE field='{field}')"
        if field == reset_field:
            present = '0'
        aggregates.extend((f'{present} AS has_{field}',
                           f"MAX(value) FILTER (WHERE field='{field}') AS {field}"))
        if field == 'genre':
            aggregates.append("MAX(genre_key) FILTER (WHERE field='genre') AS genre_key")
            continue
        base = f'recordings.{field}'
        if field in ('title', 'artist'):
            base = f'CASE WHEN first.id IS NULL THEN {base} ELSE first.{field} END'
        values.append(f'CASE WHEN c.has_{field} THEN c.{field} ELSE {base} END')
    values.extend(('CASE WHEN c.has_genre THEN c.genre_key ELSE recordings.genre_key END',
                   'CASE WHEN c.has_genre THEN CASE WHEN c.genre_key IS NULL THEN c.genre END '
                   'ELSE recordings.unresolved_genre END'))
    return ','.join(aggregates), ','.join(values)


def _refresh_recordings_sql(target, *, reset_field=None):
    aggregates, values = _resolved_values(reset_field)
    first_source = 'SELECT id,title,artist FROM track_sources WHERE recording_id=recordings.id ORDER BY id LIMIT 1'
    return f'''UPDATE recordings SET ({','.join(CANONICAL_COLUMNS)})=(
        WITH first_source AS ({first_source}), {_choice_inputs()},
        canonical AS (SELECT {aggregates} FROM choices)
        SELECT {values} FROM canonical c LEFT JOIN first_source first ON 1
    ) WHERE id IN ({target});'''


def refresh_recordings(conn, recordings):
    ids = sorted({rid for rid in recordings if rid is not None})
    if not ids:
        return
    try:
        for batch in chunked(ids):
            conn.execute(_refresh_recordings_sql(in_placeholders(batch)), batch)
    except sqlite3.OperationalError as exc:
        if 'no such table: recording_metadata_events' not in str(exc):
            raise
