"""Transfer stored state between confirmed artist identities."""
from yt_playlist.repos.state_document_files import PROVIDERS


def move_scan_time(conn, previous, target):
    conn.execute(
        'UPDATE artists AS current SET discography_scanned_at=prior.discography_scanned_at '
        'FROM artists AS prior WHERE current.id=? AND prior.id=? AND prior.discography_scanned_at IS NOT NULL '
        'AND (current.discography_scanned_at IS NULL OR current.discography_scanned_at<prior.discography_scanned_at)',
        (target, previous))
    conn.execute('UPDATE artists SET discography_scanned_at=NULL WHERE id=? AND discography_scanned_at IS NOT NULL',
                 (previous,))


def move_image_retry(conn, previous, target):
    conn.execute(
        'UPDATE artists AS current SET discovery_image_retry_at=prior.discovery_image_retry_at '
        'FROM artists AS prior WHERE current.id=? AND prior.id=? AND prior.discovery_image_retry_at IS NOT NULL '
        'AND (current.discovery_image_retry_at IS NULL OR current.discovery_image_retry_at<prior.discovery_image_retry_at)',
        (target, previous))
    conn.execute('UPDATE artists SET discovery_image_retry_at=NULL '
                 'WHERE id=? AND discovery_image_retry_at IS NOT NULL', (previous,))


def move_lastfm_cache(conn, previous, target):
    value = PROVIDERS.read(conn, f'similar:{previous}')
    if value is None:
        return
    prior = conn.execute('SELECT lastfm_fetched_at FROM artists WHERE id=?', (previous,)).fetchone()[0]
    current = conn.execute('SELECT lastfm_fetched_at FROM artists WHERE id=?', (target,)).fetchone()[0]
    if PROVIDERS.reference(conn, f'similar:{target}') is None or (prior is not None and (current is None or current < prior)):
        PROVIDERS.write(conn, f'similar:{target}', value)
        conn.execute('UPDATE artists SET lastfm_fetched_at=? WHERE id=?', (prior, target))
    PROVIDERS.clear(conn, f'similar:{previous}')
    conn.execute('UPDATE artists SET lastfm_fetched_at=NULL WHERE id=?', (previous,))
