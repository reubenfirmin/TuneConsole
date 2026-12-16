"""Maintain the selected metadata and artist credits of each recording."""
from yt_playlist.core.metadata_values import SOURCE_COLUMNS
from yt_playlist.core.sql import chunked, in_placeholders
from yt_playlist.repos import catalog_metadata, metadata_history, runtime_metadata_choices

CANONICAL_FIELDS = catalog_metadata.CANONICAL_FIELDS
CANONICAL_COLUMNS = catalog_metadata.CANONICAL_COLUMNS
OVERRIDES = catalog_metadata.OVERRIDES
_choice_inputs = catalog_metadata._choice_inputs
_resolved_values = catalog_metadata._resolved_values
_refresh = catalog_metadata._refresh_recordings_sql
refresh_recordings = catalog_metadata.refresh_recordings


def has_choice(conn, entry, field):
    choices = live_choice_sql(_choice_inputs())
    row = conn.execute(
        f'''SELECT EXISTS(WITH {choices} SELECT 1 FROM choices WHERE field=?)
        FROM recordings WHERE id=(SELECT recording_id FROM track_sources WHERE id=?)''',
        (field, entry),
    ).fetchone()
    return bool(row and row[0])


def live_choice_sql(sql):
    return sql.replace('metadata_runtime_choices', runtime_metadata_choices.VIEW)


def _refresh_credits(target, source='track_sources', *, recordings='recordings',
                     additional='recording_additional_artists'):
    return (
        f'''UPDATE {recordings} SET primary_credit_artist_id=(
            SELECT MIN(a.artist_id) FROM {source} e JOIN entry_artists a ON a.entry_id=e.id
            WHERE e.recording_id={recordings}.id
        ) WHERE id IN ({target})''',
        f'DELETE FROM {additional} WHERE recording_id IN ({target})',
        f'''INSERT INTO {additional}(recording_id,artist_id)
        SELECT DISTINCT e.recording_id,a.artist_id
        FROM {source} e JOIN entry_artists a ON a.entry_id=e.id
        JOIN {recordings} r ON r.id=e.recording_id
        WHERE e.recording_id IN ({target}) AND a.artist_id<>r.primary_credit_artist_id''',
    )


def refresh_credits(conn, recordings):
    """Project complete current credits once per affected recording."""
    if not conn.in_transaction:
        raise RuntimeError('Recording credit refresh requires an outer transaction')
    for batch in chunked(sorted(set(recordings))):
        for statement in _refresh_credits(in_placeholders(batch)):
            conn.execute(statement, batch)


def reset_value(conn, recording, field):
    if field not in CANONICAL_FIELDS:
        raise ValueError(f'Invalid canonical metadata field: {field}')
    # Restore this field's selected provider value before appending the reset.
    sql = _refresh('?', reset_field=field)
    conn.execute(live_choice_sql(sql), (recording,))
    if field == 'genre':
        return conn.execute(
            'SELECT COALESCE(g.name,r.effective_unresolved_genre),r.effective_genre_key '
            'FROM recordings r LEFT JOIN genre_catalog d ON d.key=r.effective_genre_key '
            'LEFT JOIN genre_catalog g ON g.key=COALESCE(d.redirect_key,r.effective_genre_key) WHERE r.id=?',
            (recording,),
        ).fetchone()
    return conn.execute(f'SELECT effective_{field},NULL FROM recordings WHERE id=?', (recording,)).fetchone()


def audit_choice(conn, entry, recording, field, source, prepared, at):
    if prepared.kind != 'withdrawn':
        operation = 'resolve' if source == 'conflict_resolution' else 'edit'
        value = prepared.number if prepared.number is not None else prepared.text
        metadata_history.append(conn, entry, recording, field, source, operation, value, at,
                                genre_key=prepared.genre_key)
        return
    if field in CANONICAL_FIELDS:
        value, genre_key = reset_value(conn, recording, field)
    else:
        if f'effective_{field}' not in SOURCE_COLUMNS:
            raise ValueError(f'Invalid track source metadata field: {field}')
        value, genre_key = conn.execute(
            f'SELECT effective_{field},NULL FROM track_sources WHERE id=?',
            (entry,),
        ).fetchone()
    metadata_history.append(conn, entry, recording, field, source, 'reset', value, at, genre_key=genre_key)
