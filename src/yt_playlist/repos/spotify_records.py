"""Keyed import and transfer records, including their retained file references."""
from yt_playlist.repos import collection_recovery_epoch
from yt_playlist.repos.state_document_files import SPOTIFY

IMPORT = 'spotify_import_record:'
TRANSFER = 'spotify_transfer_record:'
HISTORY = 'spotify_history_source:'
REFERENCE = ('recovery_filename', 'recovery_digest', 'recovery_bytes')
ARCHIVE_PREFIXES = {'spotify_import_jobs': IMPORT, 'spotify_transfer_receipts': TRANSFER}
FILE_PREFIXES = (*ARCHIVE_PREFIXES.values(), HISTORY)


def read(conn, key):
    return SPOTIFY.read(conn, key)


def save(conn, key, value):
    before = read(conn, key)
    if value is None:
        SPOTIFY.clear(conn, key)
    else:
        SPOTIFY.write(conn, key, value)
    if tuple((before or {}).get(field) for field in REFERENCE) != tuple((value or {}).get(field) for field in REFERENCE):
        collection_recovery_epoch.changed(conn)


def matching(conn, prefix):
    return SPOTIFY.entries(conn, prefix)


def clear(conn, prefix):
    rows = matching(conn, prefix)
    for key, _ in rows:
        SPOTIFY.clear(conn, key)
    if any(isinstance(value, dict) and value.get('recovery_filename') for _, value in rows):
        collection_recovery_epoch.changed(conn)


def next_identity(conn, prefix):
    return SPOTIFY.read(conn, prefix + 'next_id') or 1


def note_identity(conn, prefix, identity):
    if identity >= next_identity(conn, prefix):
        SPOTIFY.write(conn, prefix + 'next_id', identity + 1)


def transfer_prefix(kind, account):
    if kind not in ('playlist', 'album') or (account is not None and type(account) is not int):
        raise ValueError('Unsupported Spotify transfer owner')
    return f'{TRANSFER}{kind}:{account}:'


def transfer_key(kind, account, fingerprint):
    return transfer_prefix(kind, account) + fingerprint


def references(conn, prefix):
    return [(key, value.get('id'), *(value.get(field) for field in REFERENCE))
            for key, value in matching(conn, prefix) if key != prefix + 'next_id']
