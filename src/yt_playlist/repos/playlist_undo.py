"""Whole ordered edit snapshots owned by ordinary playlists."""
import json

from yt_playlist.core.sql import chunked, in_placeholders
from yt_playlist.repos.state_document_files import PLAYLIST_UNDO


def present(conn, playlist):
    return PLAYLIST_UNDO.reference(conn, f'playlist:{playlist}') is not None


def present_ids(conn, playlist_ids) -> set[int]:
    ids = list(dict.fromkeys(int(pid) for pid in playlist_ids if pid is not None))
    if not ids:
        return set()
    found = set()
    for batch in chunked(ids):
        owners = [f'playlist:{pid}' for pid in batch]
        placeholders = in_placeholders(owners)
        for row in conn.execute(
            'SELECT DISTINCT owner_id FROM collection_file_writes '
            f"WHERE kind=? AND file_status='ready' AND owner_id IN ({placeholders})",
            (PLAYLIST_UNDO.domain, *owners),
        ):
            owner_id = row[0]
            if isinstance(owner_id, str) and owner_id.startswith('playlist:'):
                suffix = owner_id.removeprefix('playlist:')
                if suffix.isdigit():
                    found.add(int(suffix))
    return found


def read(conn, playlist):
    return PLAYLIST_UNDO.read(conn, f'playlist:{playlist}')


def save(conn, playlist, encoded):
    if encoded is None:
        PLAYLIST_UNDO.clear(conn, f'playlist:{playlist}')
    else:
        PLAYLIST_UNDO.write(conn, f'playlist:{playlist}', json.loads(encoded))
