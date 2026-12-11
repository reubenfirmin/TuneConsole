"""Optional source artwork for import reports; SpotifyIAO owns vendor access."""
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.integrations.spotify import SpotifyIAO
from yt_playlist.providers.base import IAOProvider

_iao = SpotifyIAO()
access = IAOProvider(lambda: _iao).access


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
