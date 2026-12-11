"""Pure MusicBrainz identifier parsing and work-matcher constants."""
from urllib.parse import urlsplit
from uuid import UUID

PERFORMANCE_RELATION = 'a3005666-a872-32c3-ad06-98af558e99b0'
WORK_MATCHER_VERSION = 'recording-work-v1'
ALBUM_WORK_MATCHER_VERSION = 'official-album-work-v1'
CREDIT_WORK_MATCHER_VERSION = 'youtube-writer-work-v1'
SUPPORTED_WORK_MATCHERS = (ALBUM_WORK_MATCHER_VERSION, CREDIT_WORK_MATCHER_VERSION)


def recording_id_from_reference(reference):
    """Accept an MBID or a MusicBrainz recording page URL."""
    try:
        reference = reference.strip()
        url = urlsplit(reference)
        if url.scheme == 'https' and url.netloc == 'musicbrainz.org' and url.path.startswith('/recording/'):
            reference = url.path.removeprefix('/recording/').rstrip('/')
        return str(UUID(reference))
    except (ValueError, AttributeError):
        return None
