"""Optional source artwork for import reports; SpotifyIAO owns vendor access."""
from yt_playlist.integrations.base import AccessState, IntegrationUnavailable
from yt_playlist.integrations.spotify import SpotifyIAO

_iao = SpotifyIAO()


def access(store=None):
    return _iao.context(AccessState.for_store(store))


def thumbnail(album_url):
    """Return optional public artwork while keeping unavailable access retryable."""
    try:
        return _iao.thumbnail(album_url)
    except IntegrationUnavailable:
        return None


def track_metadata(uri):
    """Return public source facts; an outage remains retryable, never a miss."""
    return _iao.track_metadata(uri)


def clear_cache():
    _iao.clear_cache()
