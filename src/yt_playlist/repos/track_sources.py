"""Exact YouTube sources and unresolved imports share one stable source ID space."""
from yt_playlist.core import metadata_values
from yt_playlist.repos.sql import in_placeholders


FIELDS = metadata_values.ITEM_FIELDS
SOURCE_COLUMNS = tuple('effective_' + field for field in FIELDS if field not in ('title', 'artist'))


def save_to_library(conn, entries, added_at, *, origin='observed'):
    conn.executemany('UPDATE track_sources SET library_origin=?,library_added_at=? '
                     'WHERE id=? AND library_origin IS NULL',
                     ((origin, added_at, entry) for entry in entries))


def remove_from_library(conn, video_id):
    conn.execute('UPDATE track_sources SET library_origin=NULL,library_added_at=NULL '
                 'WHERE video_id=? AND library_origin IS NOT NULL', (video_id,))


def create(conn, recording, video, ref, title, artist, *, retain_original=True, local=None):
    original = (title, artist) if retain_original else (None, None)
    kind = 'local' if local else 'youtube' if video else 'unresolved'
    columns = ['recording_id', 'video_id', 'source_ref', 'title', 'artist', 'orig_title', 'orig_artist', 'source_type']
    values = [recording, video, ref, title, artist, *original, kind]
    if local:
        for column in ('local_id', 'local_root', 'local_path', 'local_revision', 'local_details', 'local_present'):
            columns.append(column)
            values.append(local[column])
    return conn.execute('INSERT INTO track_sources(' + ','.join(columns) + ') VALUES (' +
                        in_placeholders(values) + ')', values).lastrowid


def reassign(conn, video, recording):
    conn.execute('UPDATE track_sources SET recording_id=?,playback_preferred=0 WHERE video_id=? AND recording_id<>?',
                 (recording, video, recording))


def prefer_playback(conn, recording, video):
    conn.execute(
        'UPDATE track_sources SET playback_preferred=(video_id=?) '
        'WHERE recording_id=? AND video_id IS NOT NULL AND playback_preferred IS NOT (video_id=?)',
        (video, recording, video))


def write_field(conn, entry, field, value):
    if field not in FIELDS:
        raise ValueError(f'Invalid track source field: {field}')
    conn.execute(f'UPDATE track_sources SET {field}=? WHERE id=? AND {field} IS NOT ?', (value, entry, value))



