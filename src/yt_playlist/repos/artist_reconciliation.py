"""Transfer stored state between confirmed artist identities."""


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
    conn.execute(
        'UPDATE artists AS current SET lastfm_similar_json=prior.lastfm_similar_json, '
        'lastfm_fetched_at=prior.lastfm_fetched_at FROM artists AS prior '
        'WHERE current.id=? AND prior.id=? AND prior.lastfm_similar_json IS NOT NULL '
        'AND (current.lastfm_similar_json IS NULL OR (prior.lastfm_fetched_at IS NOT NULL '
        'AND (current.lastfm_fetched_at IS NULL OR current.lastfm_fetched_at<prior.lastfm_fetched_at)))',
        (target, previous))
    conn.execute('UPDATE artists SET lastfm_similar_json=NULL,lastfm_fetched_at=NULL '
                 'WHERE id=? AND lastfm_similar_json IS NOT NULL', (previous,))
