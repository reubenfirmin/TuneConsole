"""Discovery fetch history is retained independently of disposable candidates."""
from yt_playlist.core.sql import chunked
from yt_playlist.repos import album_catalog as albums
from . import discovery_sources, discovery_provenance


def fetched(conn, tokens):
    wanted = {discovery_sources.source_identity(token): token for token in tokens}
    if not wanted:
        return set()
    found = set()
    for batch in chunked(list(wanted), 200):
        clauses = ','.join('(?,?)' for _ in batch)
        params = [item for pair in batch for item in pair]
        for kind, key in conn.execute(
                f'WITH wanted(source_kind,source_identifier) AS (VALUES {clauses}) '
                'SELECT DISTINCT w.source_kind,w.source_identifier '
                'FROM wanted w JOIN discovery_origin_fetches f '
                'ON f.source_kind=w.source_kind AND f.source_identifier=w.source_identifier',
                params):
            found.add(wanted[kind, key])
    return found


def mark(conn, kind, identifier, *, album=None):
    token = identifier if kind == 'album' else f'{kind}:{identifier}'
    fields = discovery_provenance.origin_fields(conn, token)
    if album is not None:
        fields.update(kind='album', album_id=album, seed_video_id=None, genre_key=None, artist_id=None,
                      legacy_source_key=None, resolution_status='resolved', resolution_reason=None)
    origin = discovery_provenance.store_origin(conn, fields)
    if kind == 'album' and album is None:
        return
    conn.execute(
        'INSERT OR IGNORE INTO discovery_origin_fetches(origin_id,source_kind,source_identifier) '
        'VALUES (?,?,?)',
        (origin, kind, identifier),
    )


def remember(conn, tokens):
    tokens = tuple(dict.fromkeys(tokens))
    if any(not isinstance(token, str) or not token for token in tokens):
        raise ValueError('Discovery fetch history requires its exact source token')
    retained = fetched(conn, tokens)
    for token in tokens:
        if token in retained:
            continue
        kind, identifier = discovery_sources.source_identity(token)
        if not identifier:
            raise ValueError('Discovery fetch history requires its exact source identifier')
        album = albums.lookup(conn, identifier) if kind == 'album' else None
        mark(conn, kind, identifier, album=album)
