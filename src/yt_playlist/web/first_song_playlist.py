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
import atexit
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import logging
import time

from yt_playlist.core.db_context import RequestRead, sql_only_request_read

logger = logging.getLogger(__name__)
CREATE_WAIT = 3.0

# Bounded non-DB pool for one-shot YouTube playlist creation calls so network
# waits never occupy the coordinator's single DB-centric INTERACTIVE worker.
_YOUTUBE_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix='yt-first-playlist')
atexit.register(_YOUTUBE_POOL.shutdown, wait=False)


def _bounded(work, call, wait, what):
    store = getattr(getattr(work, 'coordinator', None), 'writer', None)

    def execute():
        with ExitStack() as stack:
            if store is not None and hasattr(store, '_acquire_reader'):
                stack.enter_context(sql_only_request_read())
                stack.enter_context(RequestRead(store).entered())
            return call()

    admitted = work.wrap('first_song_playlist', execute)
    try:
        pending = _YOUTUBE_POOL.submit(admitted)
    except BaseException:
        admitted.release()
        raise
    started = time.monotonic()
    try:
        result = pending.result(timeout=wait)
        logger.info('First-song playlist created: %s elapsed=%.2fs created=%s', what,
                    time.monotonic() - started, result is not None)
        return result
    except TimeoutError:
        logger.info('First-song playlist creation deferred: %s elapsed=%.2fs timeout=%.1fs', what,
                    time.monotonic() - started, wait)
        return None
    except Exception:
        logger.info('First-song playlist creation deferred: %s elapsed=%.2fs', what,
                    time.monotonic() - started, exc_info=True)
        return None


def create_first_song_playlist(work, playlists, clients, playlist_id, *, first=None, wait=CREATE_WAIT):
    """Create a saved playlist's provider copy; {'provider_id', 'index'} when done in time."""
    return _bounded(work, lambda: playlists.create_first_mirror(
        playlist_id, clients() if callable(clients) else clients, first=first,
        write=getattr(work, 'command', None)), wait, f'playlist={playlist_id}')


def create_provisional_playlist(work, playlists, clients, title, video_id, *, wait=CREATE_WAIT):
    """Create a Mix Tape's provider playlist before its local save; the provisional record or None."""
    return _bounded(work, lambda: playlists.create_provisional_mirror(
        clients() if callable(clients) else clients, title, video_id), wait, f'mix video={video_id}')
