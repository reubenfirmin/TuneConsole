"""Maintain the effective fields owned by a single YouTube source or unresolved import."""
from yt_playlist.repos import catalog_metadata
from yt_playlist.repos import track_sources


def _refresh(entry):
    values = catalog_metadata._refresh_values(source=True).replace('NEW.id', entry).replace('NEW.video_id',
        f'(SELECT video_id FROM track_sources WHERE id={entry})')
    return f"UPDATE track_sources SET ({','.join(track_sources.SOURCE_COLUMNS)})=({values}) WHERE id={entry};"


def refresh_range(conn, lower=None, upper=None, *, table='track_sources', where=None, args=()):
    values = catalog_metadata._refresh_values(source=True).replace('NEW.', 'target.')
    values = values.replace('FROM chosen c JOIN track_sources s', f'FROM chosen c JOIN "{table}" s')
    sql = f"UPDATE \"{table}\" AS target SET ({','.join(track_sources.SOURCE_COLUMNS)})=({values})"
    if where is not None:
        conn.execute(sql + ' WHERE ' + where, args)
    elif lower is None:
        conn.execute(sql)
    else:
        conn.execute(sql + ' WHERE id BETWEEN ? AND ?', (lower, upper))


def guards():
    raw = ','.join((*track_sources.FIELDS, 'video_id'))
    changed = ' OR '.join(f'OLD.{field} IS NOT NEW.{field}' for field in (*track_sources.FIELDS, 'video_id'))
    yield f'CREATE TRIGGER track_source_metadata_insert AFTER INSERT ON track_sources BEGIN {_refresh("NEW.id")} END'
    yield (f'CREATE TRIGGER track_source_metadata_update AFTER UPDATE OF {raw} ON track_sources '
           f'WHEN {changed} BEGIN {_refresh("NEW.id")} END')
    yield ('CREATE TRIGGER track_source_runtime_choice_refresh AFTER UPDATE OF '
           'runtime_metadata_choices ON track_sources WHEN NEW.runtime_metadata_choices '
           'IS NOT OLD.runtime_metadata_choices BEGIN ' + _refresh('NEW.id') + ' END')
