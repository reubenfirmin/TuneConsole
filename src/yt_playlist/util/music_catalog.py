"""Normalize native music catalog identities without acquiring library ownership."""
import re

from yt_playlist.util.duration import parse_duration

VIDEO_ID = re.compile(r'[A-Za-z0-9_-]{3,150}\Z')
ARTIST_ID = re.compile(r'UC[A-Za-z0-9_-]{6,98}\Z')
OWNED_RELEASE_PREFIX = "FEmusic_library_privately_owned_release_detail"


def is_owned_youtube_album(browse_id: str | None) -> bool:
    return (browse_id or "").startswith(OWNED_RELEASE_PREFIX)

# Stable across sources and query types: creator, recording, release, collection.
# Missing sections simply disappear without changing the remaining order.
SEARCH_SECTIONS = (('artist', 'Artists'), ('song', 'Songs'), ('album', 'Albums'), ('playlist', 'Playlists'))


def section_order(kind):
    return tuple(row[0] for row in SEARCH_SECTIONS).index('song' if kind == 'track' else kind)


def thumbnail(rows):
    for row in reversed(rows or []):
        url = row.get('url', '')
        if url.startswith('https://'):
            return url
    return ''


def _availability(row):
    value = row.get('available', row.get('isAvailable'))
    return int(value) if isinstance(value, bool) else value


def release_year(value):
    """Read a supplied release year, never a video's upload/publication date."""
    if type(value) not in (str, int):
        return None
    text = str(value).strip()
    return text if re.fullmatch(r'[0-9]{4}', text) and int(text) else None


def artist(row):
    browse_id = row.get('browseId') or row.get('channelId') or ''
    name = row.get('artist') or row.get('name') or row.get('title') or ''
    if not browse_id:
        # Native top results carry the artist's explicit ID/name pair here.
        # Multiple credits do not identify a single navigable artist.
        credits = row.get('artists')
        if isinstance(credits, list) and len(credits) == 1 and isinstance(credits[0], dict):
            browse_id = credits[0].get('id') or ''
            name = credits[0].get('name') or ''
    if not isinstance(browse_id, str) or not ARTIST_ID.fullmatch(browse_id) or not isinstance(name, str) or not name.strip():
        return None
    return {'browse_id': browse_id, 'name': name.strip()[:160],
            'thumbnail': thumbnail(row.get('thumbnails'))}


def song(row):
    video = row.get('videoId')
    if not isinstance(video, str) or not VIDEO_ID.fullmatch(video) or not row.get('title'):
        return None
    if row.get('isAvailable') is False:
        return None
    credits = _clean_credits(row.get('artists') or [])
    album = row.get('album') or {}
    return dict(video_id=video, title=row['title'],
                artist=', '.join(item['name'] for item in credits if item.get('name')),
                album=album.get('name', ''), album_browse_id=album.get('id'),
                artist_browse_id=next((item.get('id') for item in credits if item.get('id')), None),
                thumbnail=thumbnail(row.get('thumbnails')), credits=credits,
                duration_s=row.get('duration_seconds') or parse_duration(row.get('duration')),
                duration=row.get('duration') or '', video_type=row.get('videoType'),
                available=_availability(row),
                year=release_year(row.get('year')), year_source=row.get('year_source') or 'year',
                **{field: row[field] for field in ('provider_title', 'provider_artists', 'metadata_basis',
                                                  'uploaders', 'unclassified_credits') if field in row})


_ALLOWED_CREDIT_KEYS = frozenset({'name', 'id', 'browseId', 'role', 'provider'})


def _clean_credits(credits):
    if not isinstance(credits, list):
        return credits
    return [
        {k: v for k, v in item.items() if k in _ALLOWED_CREDIT_KEYS} if isinstance(item, dict) else item
        for item in credits
    ]


def source_fields(row):
    """Preserve supplied YouTube source metadata in raw and normalized catalog rows.

    An album occurrence supplies no implicit availability or official-track
    status. Keep unknown values unknown, and retain the full performing credit.
    """
    raw_credits = row.get('credits') or row.get('artists')
    credits = _clean_credits(raw_credits)
    album = row.get('album') or ''
    release = album if isinstance(album, dict) else {}
    return dict(album=release.get('name') if release else album,
        album_browse_id=row.get('album_browse_id') or row.get('album_browse') or release.get('id'),
        artist_browse_id=row.get('artist_browse_id') or next(
            (person.get('id') for person in credits or [] if isinstance(person, dict) and person.get('id')), None),
        credits=credits,
        duration_s=row.get('duration_s') or row.get('duration_seconds') or parse_duration(row.get('duration') or row.get('length')),
        available=_availability(row),
        video_type=row.get('video_type') or row.get('videoType'),
        year=release_year(row.get('year')), year_source=row.get('year_source') or 'year')
