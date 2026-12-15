"""Invalidate stored recommendation projections in the caller's transaction."""
from yt_playlist.core import sqlite as sqlite3

SERVING_SURFACES = ('album_prepared', 'home_discovery',
                    'home_revisit', 'into_recently', 'trend_rollups', 'cleanup')
RECORDING_INPUTS = frozenset({'identity_key', 'genre_key', 'unresolved_genre', 'bpm', 'danceability',
    'music_key', 'music_scale', 'mood_happy', 'mood_sad', 'mood_relaxed', 'mood_acoustic', 'instrumental'})
SOURCE_INPUTS = frozenset({'recording_id', 'video_id', 'available', 'title', 'artist', 'album', 'mb_year',
                          'duration_s', 'video_type', 'loudness', 'dynamic_complexity'})


def queue_refresh(conn):
    """Record that recommendation inputs changed in the caller's transaction."""
    try:
        conn.execute('UPDATE rec_vibe_pending SET refresh_revision=refresh_revision+1 WHERE position=0')
    except sqlite3.OperationalError as error:
        if 'no such column: refresh_revision' not in str(error):
            raise
        conn.execute(
            "UPDATE settings SET value=CAST(value AS INTEGER)+1 WHERE key='recommendation_refresh_revision'"
        )


def recordings_changed(conn, recordings, *, content=True):
    """Publish a complete catalog change for distinct recording owners."""
    from yt_playlist.repos import content_work
    recordings = set(recordings) - {None}
    if recordings:
        queue_refresh(conn)
        if content:
            for recording in sorted(recordings):
                content_work.for_recording(conn, recording)


def playlist_items_changed(conn, playlist_id):
    """Publish one ordinary playlist edit; generated queues are serving output."""
    if conn.execute('SELECT 1 FROM playlists WHERE id=? AND device_generated=0',
                    (playlist_id,)).fetchone():
        queue_refresh(conn)


def _invalidate_selection(conn):
    # Retain rollback evidence without restoring models from before an identity change.
    conn.execute('UPDATE rec_model_selection_runs SET identity_version=0 WHERE identity_version=2')


def clear_display(conn, *, retain_serving=False):
    from yt_playlist.repos import home_outputs, home_revisit_progress, listening_outputs
    surfaces = home_outputs.SURFACES - set(SERVING_SURFACES) if retain_serving else home_outputs.SURFACES
    home_outputs.clear(conn, surfaces)
    if not retain_serving:
        home_revisit_progress.clear(conn)
        listening_outputs.clear(conn)


def clear_findings(conn, *, retain_serving=False):
    from yt_playlist.repos import recommendation_reports
    from . import choice_learning_publications as choice_learning_state
    choice_learning_state.clear(conn)
    surfaces = recommendation_reports.SURFACES - {'listening_choices'} if retain_serving else recommendation_reports.SURFACES
    recommendation_reports.clear(conn, surfaces)
    if not retain_serving:
        from yt_playlist.repos.tv_recommendation_state import clear_disposable
        clear_disposable(conn)
    from yt_playlist.repos import individual_rankings
    from yt_playlist.repos.state_document_files import PREPARATION
    for pool, lane in conn.execute("SELECT id,pool_key FROM recommendation_pools WHERE surface LIKE 'home_pool:%'").fetchall():
        individual_rankings.remove(conn, pool)
        PREPARATION.clear(conn, 'clicked:' + lane)


def catalog_changed(conn):
    """Track consumers filter superseded keys, so keep their completed generation while fitting."""
    queue_refresh(conn)
    _invalidate_selection(conn)


def artist_reconciled(conn):
    """Drop artist spaces eagerly: their vocabulary and cached proposals can contain retired IDs.

    Unlike track playback eligibility, artist-vector/proposal reads do not filter redirects.
    Keeping those rows would score a retired artist as a second candidate, or reinterpret its
    vector under the surviving identity. Preserve independent track spaces; queue a coherent
    rebuild and clear the artist fingerprint so even unchanged inputs repopulate emptied caches.
    """
    conn.execute('DELETE FROM artist_embedding_files')
    clear_display(conn, retain_serving=True)
    clear_findings(conn, retain_serving=True)
    from yt_playlist.repos.model_state import ArtistModelUpdate, save_artist
    save_artist(conn, ArtistModelUpdate(encoder=None, fit_fingerprint=None), None)
    queue_refresh(conn)
    _invalidate_selection(conn)
