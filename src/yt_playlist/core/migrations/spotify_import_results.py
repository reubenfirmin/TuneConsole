"""Retain source descriptions while retiring the preview/confirmation workflow."""
import json

from yt_playlist.repos import collection_documents, spotify_records, worker_settings
from .collection_file_layout import read_old

NAME = 'spotify_import_actual_results'


def _records(conn):
    prefix = spotify_records.IMPORT
    return conn.execute('SELECT key,value FROM settings WHERE substr(key,1,?)=?', (len(prefix), prefix)).fetchall()


def install(conn, _context):
    for key, raw in _records(conn):
        if key == spotify_records.IMPORT + 'next_id':
            continue
        row = json.loads(raw)
        document = read_old(*(row[field] for field in spotify_records.REFERENCE),
                            kind='spotify-import', owner=row['id'])
        prepared = document.pop('prepared', None)
        document.pop('preview_token', None)
        if prepared:
            document['source'] = {
                'playlists': [{key: playlist[key] for key in ('name', 'description', 'tracks') if key in playlist}
                              for playlist in prepared.get('playlists', ())],
                'albums': [{key: album[key] for key in ('title', 'artist', 'uri', 'year') if key in album}
                           for album in prepared.get('albums', ())]}
        if row['status'] == 'preview':
            row['status'] = 'interrupted'
        reference = collection_documents.publish(conn, 'spotify-import', row['id'], document)
        # This historical schema still owns reference notifications in SQL.
        worker_settings.save(conn, key, json.dumps({**row, **dict(zip(spotify_records.REFERENCE, reference))}))


def validate(conn):
    if any(json.loads(raw)['status'] == 'preview'
           for key, raw in _records(conn)
           if key != spotify_records.IMPORT + 'next_id'):
        raise ValueError('Retired Spotify import preview remains')
