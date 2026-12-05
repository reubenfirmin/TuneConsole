"""Remove confirmed playback from the saved recommendation display counts."""
import json

NAME = 'discovery_shown_excludes_playback'


def install(conn, _context):
    # Keep all exposure timestamps: a confirmed play still starts the existing
    # expiry clock. Historical browser views lack surface provenance, so only
    # playback keys can be unambiguously excluded from the old shown counts.
    rows = conn.execute('SELECT id,discovery_views FROM recordings '
                        "WHERE discovery_entry_id IS NOT NULL AND discovery_views<>'{}'").fetchall()
    conn.executemany('UPDATE recordings SET discovery_offered_count=? WHERE id=?',
                     [(sum(not key.startswith('play:') for key in json.loads(views)), recording)
                      for recording, views in rows])


def validate(conn):
    # A one-time data correction adds no persistent schema requirement.
    pass
