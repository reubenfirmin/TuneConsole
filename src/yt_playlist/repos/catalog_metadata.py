"""Current source metadata projection and the retained decision audit."""
from yt_playlist.core import metadata_values
from yt_playlist.repos import metadata_history
from yt_playlist.repos import track_sources
from yt_playlist.core.metadata_values import RUNTIME_CODES as CODES


FIELDS = (*metadata_values.ITEM_FIELDS, *metadata_values.RECORDING_FIELDS)
COLUMNS = {f'effective_{field}': metadata_values.column_type(field) for field in FIELDS if field != 'genre'}
COLUMNS.update(effective_genre_key='TEXT', effective_unresolved_genre='TEXT')


def _refresh_values(*, source=False):
    # Resolve choices on writes. Each choice contributes a presence bit, so a
    # selected null or blank survives updates to its underlying provider value.
    choices = '''WITH choices AS (
        SELECT c.field, COALESCE(c.number_value,c.text_value) AS value, c.genre_key
        FROM current_runtime_choices c WHERE c.entry_id=NEW.id AND c.kind<>0'''
    choices += '\n    ), chosen AS (SELECT '
    aggregate = []
    for field in FIELDS:
        code = CODES[field]
        aggregate.extend((f'MAX(field={code}) AS has_{field}', f'MAX(value) FILTER (WHERE field={code}) AS {field}'))
    aggregate.append(f"MAX(genre_key) FILTER (WHERE field={CODES['genre']}) AS genre_key")
    values = []
    columns = track_sources.SOURCE_COLUMNS if source else COLUMNS
    for column in columns:
        field = column.removeprefix('effective_')
        if field == 'genre_key':
            values.append('CASE WHEN c.has_genre THEN c.genre_key ELSE r.genre_key END')
        elif field == 'unresolved_genre':
            values.append('CASE WHEN c.has_genre THEN CASE WHEN c.genre_key IS NULL THEN c.genre END ELSE r.unresolved_genre END')
        else:
            fallback = f'r.{field}' if field in metadata_values.RECORDING_FIELDS else f'COALESCE(y.{field},u.{field})'
            if field == 'available':
                fallback = f'CASE WHEN NEW.video_id IS NULL THEN 0 ELSE {fallback} END'
            if source:
                fallback = fallback.replace(f'COALESCE(y.{field},u.{field})', f's.{field}')
            values.append(f'CASE WHEN c.has_{field} THEN c.{field} ELSE {fallback} END')
    if source:
        return (choices + ','.join(aggregate) + ' FROM choices) SELECT ' + ','.join(values)
                + ' FROM chosen c JOIN track_sources s ON s.id=NEW.id')
    return (choices + ','.join(aggregate) + ' FROM choices) SELECT ' + ','.join(values) +
        ' FROM chosen c JOIN recordings r ON r.id=NEW.recording_id '
        'LEFT JOIN youtube_items y ON y.video_id=NEW.video_id LEFT JOIN unresolved_items u ON u.entry_id=NEW.id')


def audit(conn, entry, recording, field, source, operation, value, at, *, genre_key=None, evidence=None):
    metadata_history.append(conn, entry, recording, field, source, operation, value, at,
                            genre_key=genre_key, evidence=evidence)
