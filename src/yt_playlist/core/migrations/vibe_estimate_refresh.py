"""Queue recalculation of Vibe estimates when the updated app starts normally."""

NAME = 'vibe_unshrunk_estimates'


def install(conn, _context):
    # Heuristic changes request background work through the normal upgrade path,
    # without storing a heuristic version or requiring a different app launch.
    # Keep an active cursor; its completed prefix needs a follow-up pass too.
    active = conn.execute("SELECT cursor FROM rec_vibe_pending WHERE group_key='*'").fetchone()
    conn.execute('INSERT OR IGNORE INTO rec_vibe_pending(group_key) VALUES (?)',
                 ('*next' if active and active[0] else '*',))


def validate(conn):
    # The request may already have been consumed by the existing content worker.
    # Upgrade completion records queueing, not completion of background scoring.
    pass
