"""Whole ordered edit snapshots owned by ordinary playlists."""
import json

from yt_playlist.repos.state_document_files import PLAYLIST_UNDO


def present(conn, playlist):
    return PLAYLIST_UNDO.reference(conn, f'playlist:{playlist}') is not None


def read(conn, playlist):
    return PLAYLIST_UNDO.read(conn, f'playlist:{playlist}')


def save(conn, playlist, encoded):
    if encoded is None:
        PLAYLIST_UNDO.clear(conn, f'playlist:{playlist}')
    else:
        PLAYLIST_UNDO.write(conn, f'playlist:{playlist}', json.loads(encoded))
