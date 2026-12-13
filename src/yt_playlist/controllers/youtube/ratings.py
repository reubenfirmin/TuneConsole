"""Validate account writes before a feature publishes its local result."""
from yt_playlist.core.action_errors import ActionInputError


def confirm_rating(client, video, status, *, retry=None):
    # A rejected status is conclusive. Only the interactive caller retries
    # transport errors. The background inbox schedules its own next attempt.
    result = retry(lambda: client.rate_song(video, status)) if retry else client.rate_song(video, status)
    if isinstance(result, dict) and result.get('status', 'STATUS_SUCCEEDED') != 'STATUS_SUCCEEDED':
        raise ActionInputError('rating_rejected')


def confirm_saved(client, album, *, saved):
    audio_id = album.get('audioPlaylistId')
    if not audio_id:
        raise ActionInputError('album_unavailable')
    result = client.rate_playlist(audio_id, 'LIKE' if saved else 'INDIFFERENT')
    confirmed = (result is None or result is True or
                 isinstance(result, dict) and result.get('status') in (None, 'STATUS_SUCCEEDED'))
    if not confirmed:
        raise ActionInputError('album_save_rejected' if saved else 'album_remove_rejected')
