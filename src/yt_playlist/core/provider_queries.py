"""Local query prerequisites, separate from provider absence and network retry state."""
from uuid import UUID


def recording_mbid(value):
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        return None


def lastfm_ready(title, artist):
    return bool((title or '').strip() and (artist or '').strip())


def deferred_reason(provider, track):
    if provider == 'lastfm' and not lastfm_ready(track.get('title'), track.get('artist')):
        return 'Waiting for title and artist metadata.'
    if provider == 'wikidata' and not recording_mbid(track.get('mb_recording_id')):
        return 'Waiting for a MusicBrainz recording ID.'
    return ''
