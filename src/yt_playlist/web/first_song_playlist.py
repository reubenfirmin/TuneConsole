"""One bounded creation shared by every playlist-first launch.

On Air seeds, Mix Tape cards and saved-playlist Play open their playlist from
the first navigation. That needs the provider playlist ID, so the launch makes
one create call holding the first saved song and waits for it briefly. There is
no readback, confirmation poll or retry here, and nothing afterward waits on
YouTube: the remaining songs are appended by one-way extension commands. If the
create is slow or fails, the caller plays the bare first song; a saved create
marker lets the ordinary mirror pass adopt a lost response without a second
create.
"""
import logging
import time

from yt_playlist.core.worker_coordinator import INTERACTIVE

logger = logging.getLogger(__name__)
CREATE_WAIT = 3.0


def _bounded(work, call, wait, what):
    pending = work.start_worker(lambda: work.run_worker('playlist_mirror', call),
                                worker='radio_launch', priority=INTERACTIVE)
    started = time.monotonic()
    try:
        result = pending.result(timeout=wait)
        logger.info('First-song playlist created: %s elapsed=%.2fs created=%s', what,
                    time.monotonic() - started, result is not None)
        return result
    except Exception:
        logger.info('First-song playlist creation deferred: %s elapsed=%.2fs', what,
                    time.monotonic() - started, exc_info=True)
        return None


def create_first_song_playlist(work, playlists, clients, playlist_id, *, first=None, wait=CREATE_WAIT):
    """Create a saved playlist's provider copy; {'provider_id', 'index'} when done in time."""
    return _bounded(work, lambda: playlists.create_first_mirror(
        playlist_id, clients() if callable(clients) else clients, first=first), wait, f'playlist={playlist_id}')


def create_provisional_playlist(work, playlists, clients, title, video_id, *, wait=CREATE_WAIT):
    """Create a Mix Tape's provider playlist before its local save; the provisional record or None."""
    return _bounded(work, lambda: playlists.create_provisional_mirror(
        clients() if callable(clients) else clients, title, video_id), wait, f'mix video={video_id}')
