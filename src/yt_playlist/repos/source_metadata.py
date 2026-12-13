"""Maintain the effective fields owned by a single YouTube source, local file or unresolved import."""
from yt_playlist.core.metadata_values import SOURCE_COLUMNS
from yt_playlist.core.sql import chunked, in_placeholders
from yt_playlist.repos import catalog_metadata, recording_selection


def refresh_entries(conn, entries):
    ids = sorted({eid for eid in entries if eid is not None})
    if not ids:
        return
    values = catalog_metadata._refresh_values().replace('NEW.', 'target.')
    recordings = set()
    for batch in chunked(ids):
        marks = in_placeholders(batch)
        conn.execute(
            f'UPDATE "track_sources" AS target SET ({",".join(SOURCE_COLUMNS)})=({values}) '
            f'WHERE id IN ({marks})',
            batch,
        )
        recordings.update(
            row[0]
            for row in conn.execute(
                f'SELECT DISTINCT recording_id FROM track_sources WHERE id IN ({marks})',
                batch,
            )
        )
    if recordings:
        catalog_metadata.refresh_recordings(conn, recordings)
        recording_selection.refresh(conn, recordings)


def refresh_range(conn, lower=None, upper=None, *, table='track_sources', where=None, args=()):
    values = catalog_metadata._refresh_values().replace('NEW.', 'target.')
    values = values.replace('FROM chosen c JOIN track_sources s', f'FROM chosen c JOIN "{table}" s')
    sql = f'UPDATE "{table}" AS target SET ({",".join(SOURCE_COLUMNS)})=({values})'
    if where is not None:
        conn.execute(sql + ' WHERE ' + where, args)
    elif lower is None:
        conn.execute(sql)
    else:
        conn.execute(sql + ' WHERE id BETWEEN ? AND ?', (lower, upper))
    if table == 'track_sources':
        condition, parameters = (' WHERE ' + where, args) if where is not None else (
            ('', ()) if lower is None else (' WHERE id BETWEEN ? AND ?', (lower, upper)))
        recordings = [
            row[0]
            for row in conn.execute(
                'SELECT DISTINCT recording_id FROM track_sources AS target' + condition,
                parameters,
            )
        ]
        if recordings:
            catalog_metadata.refresh_recordings(conn, recordings)
            recording_selection.refresh(conn, recordings)
