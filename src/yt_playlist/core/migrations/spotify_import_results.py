"""Retain source descriptions while retiring the preview/confirmation workflow."""
import json

from yt_playlist.core import collection_recovery
from yt_playlist.repos import spotify_records

NAME = 'spotify_import_actual_results'


def install(conn, _context):
    for key, raw in list(spotify_records.matching(conn, spotify_records.IMPORT)):
        if key == spotify_records.IMPORT + 'next_id':
            continue
        row = json.loads(raw)
        document = collection_recovery.read(*(row[field] for field in spotify_records.REFERENCE),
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
        reference = collection_recovery.publish(conn, 'spotify-import', row['id'], document)
        spotify_records.save(conn, key, {**row, **dict(zip(spotify_records.REFERENCE, reference))})


def validate(conn):
    if any(json.loads(raw)['status'] == 'preview'
           for key, raw in spotify_records.matching(conn, spotify_records.IMPORT)
           if key != spotify_records.IMPORT + 'next_id'):
        raise ValueError('Retired Spotify import preview remains')
