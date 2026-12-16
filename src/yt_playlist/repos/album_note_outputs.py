"""Bounded editorial cache on exact album provider IDs."""
import json

from yt_playlist.repos import recommendation_outputs
from yt_playlist.repos import album_note_requests
from yt_playlist.repos.state_document_files import PROVIDERS

MAX_NOTES = 128


def encode(browse, note):
    if not isinstance(browse, str) or not browse or not isinstance(note, dict):
        raise ValueError('Album note output requires a release ID and an object')
    recommendation_outputs.encode('album_notes', browse, note)
    return json.dumps(note, allow_nan=False, separators=(',', ':'))


def read(conn):
    return {browse: PROVIDERS.read(conn, f'note:{browse}') for browse, in conn.execute(
        "SELECT provider_id FROM album_provider_ids "
        "WHERE provider='youtube' AND note_output_order IS NOT NULL ORDER BY note_output_order")}


def read_many(conn, browses):
    ids = tuple(dict.fromkeys(browse for browse in browses if isinstance(browse, str) and browse))
    if not ids:
        return {}
    from yt_playlist.core.sql import in_placeholders
    rows = conn.execute(
        "SELECT provider_id FROM album_provider_ids "
        "WHERE provider='youtube' AND note_output_order IS NOT NULL "
        f"AND provider_id IN ({in_placeholders(ids)})",
        ids,
    ).fetchall()
    return {browse: PROVIDERS.read(conn, f'note:{browse}') for browse, in rows}


def store(conn, browse, raw):
    album_note_requests.admit(conn, browse)
    conn.execute("UPDATE album_provider_ids SET note_output_order="
                 "(SELECT COALESCE(MAX(note_output_order),0)+1 FROM album_provider_ids) "
                 "WHERE provider='youtube' AND provider_id=?", (browse,))
    PROVIDERS.write(conn, f'note:{browse}', json.loads(raw))


def clear(conn, browses):
    for browse in browses:
        conn.execute("UPDATE album_provider_ids SET note_output_order=NULL WHERE provider='youtube' AND provider_id=?", (browse,))
        PROVIDERS.clear(conn, f'note:{browse}')
