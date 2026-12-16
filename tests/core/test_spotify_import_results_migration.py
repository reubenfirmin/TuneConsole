"""Upgrade existing previews through the ordinary startup migration runner."""
import json
from yt_playlist.core import sqlite as sqlite3

from yt_playlist.core import collection_recovery
from yt_playlist.core.migrations import migrate, regular, schema_bootstrap
from yt_playlist.repos import collection_documents, spotify_records


def test_startup_retires_preview_and_keeps_source_and_completed_report(tmp_path, monkeypatch):
    with sqlite3.connect(tmp_path / 'spotify.db') as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            conn.execute('BEGIN')
            schema_bootstrap.install_release(conn, 1.)
        with monkeypatch.context() as predecessor:
            predecessor.setattr(regular, 'CHANGES', regular.CHANGES[:279])
            migrate(conn)
        source = {'playlists': [{'name': 'Saved mix', 'tracks': [
            {'title': 'Original song', 'artist': 'Artist', 'uri': 'spotify:track:one'}]}],
            'albums': [{'title': 'Album', 'artist': 'Artist', 'uri': 'spotify:album:one'}]}
        completed = {'details': {'unmatched_tracks': [{'title': 'Missing song'}]}}
        with conn:
            for owner, status, document in (
                (1, 'preview', {'prepared': source, 'preview_token': 'retired-token'}),
                (2, 'done', {'report': completed}),
            ):
                reference = collection_documents.publish(conn, 'spotify-import', owner, document)
                conn.execute('INSERT INTO settings(key,value) VALUES (?,?)', (spotify_records.IMPORT + str(owner), json.dumps({
                    'id': owner, 'status': status,
                    **dict(zip(spotify_records.REFERENCE, reference))})))
            spotify_records.note_identity(conn, spotify_records.IMPORT, 2)
        migrate(conn)
        migrate(conn)
        regular.validate(conn)
        preview = spotify_records.read(conn, spotify_records.IMPORT + '1')
        assert preview['status'] == 'interrupted'
        restored = collection_recovery.read(*(preview[key] for key in spotify_records.REFERENCE),
                                            kind='spotify-import', owner=1)
        assert restored == {'source': source}
        done = spotify_records.read(conn, spotify_records.IMPORT + '2')
        assert done['status'] == 'done'
        assert collection_recovery.read(*(done[key] for key in spotify_records.REFERENCE),
                                        kind='spotify-import', owner=2) == {'report': completed}
        assert conn.execute('SELECT name FROM schema_changes WHERE version=280').fetchone()[0] == 'spotify_import_actual_results'
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
