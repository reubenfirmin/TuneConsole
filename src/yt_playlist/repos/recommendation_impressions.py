"""Home rotation and cooldowns, one counter per surface and subject."""
CARD = 'card'
STORY = 'into_recently'
STORY_VIEW_COOLDOWN_S = 6 * 3600
EDITORIAL = 'listening_editorial'


def counts(conn, surface):
    return {subject: [views, last] for subject, views, last in conn.execute(
        'SELECT subject,views,last_shown FROM recommendation_exposure_counts WHERE surface=?', (surface,))}


def exposure(conn, surface, subject):
    return conn.execute('SELECT views,last_shown FROM recommendation_exposure_counts '
                        'WHERE surface=? AND subject=?', (surface, subject)).fetchone()


def record(conn, surface, subject, views, now):
    conn.execute("""INSERT INTO recommendation_exposure_counts(surface,subject,views,first_shown,last_shown)
                    VALUES(?,?,?,?,?) ON CONFLICT(surface,subject) DO UPDATE SET
                    views=excluded.views,last_shown=excluded.last_shown""", (surface, subject, views, now, now))


def advance(conn, surface, subjects, now, *, eligible):
    changed = False
    for subject in subjects:
        prior = exposure(conn, surface, subject)
        if prior is None or (prior[1] is not None and eligible(prior[1])):
            record(conn, surface, subject, prior[0] + 1 if prior else 1, now)
            changed = True
    return changed


def rekey(conn, old_key, new_key):
    if old_key == new_key:
        return
    conn.execute("""INSERT INTO recommendation_exposure_counts(surface,subject,views,first_shown,last_shown)
                    SELECT surface,?,views,first_shown,last_shown FROM recommendation_exposure_counts WHERE subject=?
                    ON CONFLICT(surface,subject) DO UPDATE SET views=views+excluded.views,
                    first_shown=min(first_shown,excluded.first_shown),
                    last_shown=coalesce(max(last_shown,excluded.last_shown),last_shown,excluded.last_shown)""",
                 (new_key, old_key))
    conn.execute('DELETE FROM recommendation_exposure_counts WHERE subject=?', (old_key,))


def clear(conn):
    conn.execute('DELETE FROM recommendation_exposure_counts')
