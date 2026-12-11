"""Explicit provider links, never search results or matching artist names."""
import logging
import re
from urllib.parse import urlsplit
from uuid import UUID

from yt_playlist.providers import discogs, musicbrainz


logger = logging.getLogger(__name__)
OWNED_ARTIST_PREFIX = 'FEmusic_library_privately_owned_artist_detail'


def external_reference(url):
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
        invalid = parts.scheme not in ('http', 'https') or parts.username or parts.password or parts.port
    except ValueError:
        return None
    if invalid:
        return None
    host, path = parts.hostname, parts.path.rstrip('/')
    if host in ('youtube.com', 'www.youtube.com', 'music.youtube.com'):
        match = re.fullmatch(r'/channel/(UC[A-Za-z0-9_-]{22})', path)
        return ('youtube', match[1]) if match else None
    if host in ('discogs.com', 'www.discogs.com'):
        match = re.fullmatch(r'/(?:[a-z]{2}/)?artist/([1-9]\d*)(?:-[^/]*)?', path)
        return ('discogs', match[1]) if match else None
    if host in ('musicbrainz.org', 'www.musicbrainz.org') and path.startswith('/artist/'):
        try:
            return 'musicbrainz', str(UUID(path.removeprefix('/artist/')))
        except ValueError:
            return None
    return None


def lookup(provider, identity, *, store, youtube=None):
    """Keep the exact lookup and the links that can establish shared identity."""
    if provider == 'youtube':
        if youtube is None or not isinstance(identity, str) or identity.startswith(OWNED_ARTIST_PREFIX):
            return None
        try:
            data = youtube.get_artist(identity)
        except (KeyError, IndexError, TypeError, ValueError) as error:
            # ytmusicapi parses changing response layouts here. This completed
            # lookup supplies no proof; the hourly sweep can retry it without
            # preventing investigation of later artists. Transport errors keep
            # their existing retry path in the caller.
            logger.warning('Unparseable YouTube artist response for %s: %s: %s',
                           identity, type(error).__name__, str(error).partition('\n')[0][:240])
            return None
        if not isinstance(data, dict):
            logger.warning('Invalid YouTube artist response for %s: %s', identity, type(data).__name__)
            return None
        channel = data.get('channelId')
        # The subscription channel is a separate namespace from Music browse
        # IDs. Equal subscription channels corroborate two explicit lookups;
        # a name or a related-artist shelf does not.
        if not isinstance(channel, str) or not re.fullmatch(r'UC[A-Za-z0-9_-]{22}', channel):
            return None
        return {'provider': provider, 'identity': identity, 'name': data.get('name'),
                'links': [['youtube_channel', channel]]}
    if provider == 'musicbrainz':
        data = musicbrainz.artist_details(identity, store=store)
        urls = [(relation.get('url') or {}).get('resource') for relation in data.get('relations') or []
                if isinstance(relation, dict) and not relation.get('ended')]
    elif provider == 'discogs':
        data = discogs.artist_details(identity, store=store)
        urls = data.get('urls', [])
    else:
        return None
    if str(data.get('id')) != identity:
        return None
    links = [{'url': url, 'reference': list(reference)} for url in urls
             if (reference := external_reference(url)) is not None]
    return {'provider': provider, 'identity': identity, 'name': data.get('name'),
            'links': [link['reference'] for link in links], 'urls': links}
