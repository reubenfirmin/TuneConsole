"""Select the actual First sounds album at its listening entry point."""

MIN_MIXES = 4


def starter_album(store):
    """Choose a real release immediately, without models or provider requests.

    Saved albums need no materialized tracks: the existing album player obtains
    the complete release at play time. Otherwise prefer known releases by artists
    with several owned songs or listening days. An incidental track is never
    presented as a complete album tracklist.
    """
    with store.read_view() as reader:
        selected = select_starter_album(reader.collection.get_saved_albums(), saved=True)
        if selected:
            return selected
        # Count distinct owned recordings, not playlist occurrences or partial
        # imports. Catalog releases need not have been saved to be worth trying.
        return select_starter_album(reader.readiness.familiar_albums(), saved=False)


def select_starter_album(albums, *, saved):
    """Detached release selection; an incidental track never supplies a tracklist."""
    from yt_playlist.library.album_fetch import is_owned_youtube_album
    usable = [album for album in albums if bool(album.get('title')) and (
        (album.get('browse') or '').startswith('MPRE') or is_owned_youtube_album(album.get('browse') or ''))]
    if not usable:
        return None
    album = next((album for album in usable if album.get('type') != 'Single'), usable[0]) if saved else usable[0]
    return {**album, 'saved': saved, 'owned_youtube_album': is_owned_youtube_album(album['browse'])}
