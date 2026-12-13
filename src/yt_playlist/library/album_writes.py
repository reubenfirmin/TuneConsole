"""Confirmed album ratings and their account-scoped local publication."""
from yt_playlist.controllers.youtube.ratings import confirm_saved
from yt_playlist.util.thumbnails import best_thumb


def set_saved(store, client, account_id, browse_id, album, *, saved, fallback=None):
    """Publish membership only after the supported YouTube acknowledgement succeeds.

    Older clients return None for success; current clients can return a boolean
    or a response dictionary. Explicit rejection never changes local ownership.
    The caller owns account selection and runs this blocking operation off-loop.
    """
    confirm_saved(client, album, saved=saved)
    if not saved:
        store.collection.remove_saved_album(browse_id, account_id=account_id)
        return
    store.collection.add_saved_album(saved_album(browse_id, album, fallback), account_id=account_id)


def saved_album(browse_id, album, fallback=None):
    """Detached metadata projection shared by collection writers."""
    fallback = fallback or {}
    artist = ', '.join(a['name'] for a in (album.get('artists') or []) if a.get('name'))
    return {
        'browse': browse_id, 'title': album.get('title') or fallback.get('title'),
        'artist': artist or fallback.get('artist') or '',
        'year': album.get('year') or fallback.get('year'), 'type': album.get('type'),
        'thumbnail': best_thumb(album.get('thumbnails')) or fallback.get('thumbnail'),
        'credits': album.get('artists'),
    }
