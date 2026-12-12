"""Current publication of library-wide listening facets for Home."""
from yt_playlist.repos.state_document_files import HOME


KEY = 'library_taste_summary'


def read(conn):
    value = HOME.read(conn, 'taste-summary')
    return value['payload'] if value is not None else None


def present(conn):
    return HOME.reference(conn, 'taste-summary') is not None


def publish(conn, summary, now):
    if not isinstance(summary, dict):
        raise ValueError('Library taste summary must be a JSON object')
    HOME.write(conn, 'taste-summary', {'payload': summary, 'built_at': now})


def clear(conn):
    HOME.clear(conn, 'taste-summary')
