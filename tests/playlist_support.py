"""Read and replace saved playlist membership through public store APIs."""
from yt_playlist.repos import track_sources


def playlist_videos(store, playlist_id):
    return [row[0] for row in store.conn.execute(
        'SELECT s.video_id FROM playlist_items p JOIN track_sources s ON s.id=p.track_source_id '
        'WHERE p.playlist_id=? ORDER BY p.position', (playlist_id,))]


def replace_videos(store, playlist_id, tracks, now=1, title=None):
    ids = [store.playlists._observe_video(track) for track in tracks]
    store.playlists.set_playlist_tracks(playlist_id, ids)
    with store.conn:
        track_sources.save_to_library(store.conn, ids, now)
        if title is not None:
            store.conn.execute('UPDATE playlists SET title=? WHERE id=?', (title, playlist_id))
