"""Reopen untyped YouTube sources for get_song video_type repair and schedule broadened work sweep."""
import json

from yt_playlist.repos import worker_settings

NAME = 'recheck_untyped_youtube_sources'
_WORK_SWEEP_KEY = 'catalog_provider_work_sweep'


def install(conn, _context):
    # Sources previously settled via get_watch_playlist or album projection
    # could retain metadata_checked_at without video_type; clear their check
    # timestamp once so catalog_source_grooming can populate video_type via get_song.
    conn.execute(
        '''UPDATE track_sources
           SET metadata_checked_at = NULL
           WHERE source_type = 'youtube'
             AND effective_available IS NOT 0
             AND (video_type IS NULL OR trim(video_type) = '')
             AND metadata_checked_at IS NOT NULL'''
    )
    raw = worker_settings.read(conn, _WORK_SWEEP_KEY)
    if raw:
        try:
            state = json.loads(raw)
        except ValueError:
            state = None
        if isinstance(state, dict) and ('next_at' in state or 'cursor' in state):
            updated = {'metadata_search': True}
            if isinstance(state.get('retries'), dict) and state['retries']:
                updated['retries'] = state['retries']
            worker_settings.save(conn, _WORK_SWEEP_KEY, json.dumps(updated))


def validate(_conn):
    # Operational queue reopening only; later checks may legitimately stamp
    # metadata_checked_at on sources where YouTube omits musicVideoType.
    pass
