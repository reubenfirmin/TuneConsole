"""Recording identity inside Radio; real video IDs only at the player boundary."""


def excluded(track, identities):
    """Accept recording exclusions and YouTube source exclusions from native playback.

    A missing video ID never identifies a song. In particular, excluding one
    file must not exclude every other recording whose video_id is None.
    """
    return track['key'] in identities or bool(track.get('video_id') and track['video_id'] in identities)
