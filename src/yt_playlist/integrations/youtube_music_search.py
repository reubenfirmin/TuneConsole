"""Retain provider credit roles omitted by ytmusicapi's shared run parser."""
import re

from ytmusicapi.parsers import songs


_parse_song_run = songs.parse_song_run


def _role_run(run):
    parsed = _parse_song_run(run)
    if parsed['type'] == 'artist':
        endpoint = (run.get('navigationEndpoint') or {}).get('browseEndpoint') or {}
        context = (endpoint.get('browseEndpointContextSupportedConfigs') or {}).get(
            'browseEndpointContextMusicConfig') or {}
        if page_type := context.get('pageType'):
            parsed['data']['pageType'] = page_type
    return parsed


# Search shelves, top results and continuation pages all use parse_song_runs,
# which resolves this function on the songs module. Install once at import;
# never swap SDK globals around a request on shared concurrent clients.
songs.parse_song_run = _role_run


def search_description(row):
    """Return performer metadata with the original provider evidence retained."""
    if not isinstance(row, dict) or not isinstance(row.get('artists'), list):
        return row
    credits = row['artists']
    artists, uploaders, unclassified = [], [], []
    for credit in credits:
        page_type = credit.get('pageType') if isinstance(credit, dict) else None
        destination = (artists if page_type == 'MUSIC_PAGE_TYPE_ARTIST' else
                       uploaders if page_type == 'MUSIC_PAGE_TYPE_USER_CHANNEL' else unclassified)
        destination.append(credit)
    described = {**row, 'artists': artists, 'uploaders': uploaders,
                 'unclassified_credits': unclassified, 'provider_artists': credits}
    # The video kind cannot identify the role of a credit. Only an explicit
    # uploader endpoint permits interpreting "Artist - Title" in its place.
    # Genuine performer credits always take precedence, even on user uploads.
    if artists or not uploaders:
        return described
    parts = re.split(r'\s+[-–—]\s+', row.get('title') or '', maxsplit=1)
    if len(parts) != 2 or not all(part.strip() for part in parts):
        return described
    performer, title = (part.strip() for part in parts)
    described.update(title=title, artist=performer, artists=[{'name': performer}],
                     provider_title=row['title'], metadata_basis='video_title')
    for field in ('credits', 'performer_ids', 'artist_browse_id'):
        described.pop(field, None)
    return described
