"""Retire backend append receipts; playlist membership remains authoritative."""
import json

NAME = 'extension_playlist_requirements'


def install(conn, context):
    for row in conn.execute('SELECT id,mirror_attempt FROM playlists WHERE mirror_attempt IS NOT NULL'):
        attempt = json.loads(row[1])
        if 'appended' in attempt:
            # The desired recordings already live in playlist_items. Browser
            # requirements use duplicate-rejecting adds, including after restart.
            del attempt['appended']
            conn.execute('UPDATE playlists SET mirror_attempt=? WHERE id=?', (json.dumps(attempt), row[0]))


def validate(conn):
    pass  # No relational schema change; historical JSON is read only at upgrade.
