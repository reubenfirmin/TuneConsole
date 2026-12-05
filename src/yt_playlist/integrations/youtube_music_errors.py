"""Application-facing YouTube Music errors and complete-list evidence."""
from yt_playlist.integrations.youtube_music_diagnostics import response_shape


class YouTubeMusicError(Exception):
    """A provider operation failed without a confirmed result."""


class YouTubeMusicResponseError(YouTubeMusicError, ValueError):
    """A completed provider read could not supply usable metadata."""


class LibrarySnapshotError(ValueError):
    def __init__(self, resource, reason, response, page, *, item=None, status_code=None):
        self.resource, self.page, self.status_code = resource, page, status_code
        self.reason = reason
        position = f"; item={item}" if item is not None else ""
        super().__init__(f"{resource} snapshot {reason}; page={page}{position}; shape={response_shape(response)}")


class PlaylistSnapshot(list):
    """Only a complete provider read can establish an empty playlist library."""
    complete = True


class PlaylistBrowseShell(LibrarySnapshotError):
    """The first browse response contains page metadata without a playlist."""
