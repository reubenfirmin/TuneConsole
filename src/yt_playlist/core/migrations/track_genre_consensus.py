"""Queue track genre providers without clearing existing selections first."""

NAME = 'track_genre_consensus'
GENRE_PROVIDERS = ('musicbrainz', 'lastfm', 'discogs', 'deezer', 'itunes', 'wikidata')


def install(conn, context):
    # A fresh track result replaces a previous selection. An unavailable or
    # inconclusive provider must not leave the library with blank genres.

    # Album genre is now a summary of its current tracks, not an independent
    # artist-majority cache. Old album values had no reliable source lineage.
    conn.execute('UPDATE albums SET genre_key=NULL,unresolved_genre=NULL '
                 'WHERE discovery_found_at IS NOT NULL '
                 'AND (genre_key IS NOT NULL OR unresolved_genre IS NOT NULL)')
    placeholders = ','.join('?' for _ in GENRE_PROVIDERS)
    conn.execute("UPDATE enrichment_provider_state SET queued=1 "
                 f'WHERE provider IN ({placeholders})', GENRE_PROVIDERS)


def validate(conn):
    # The queued flag is consumed by the worker. A completed lookup must not
    # make an already-applied migration fail validation on the next launch.
    return None
