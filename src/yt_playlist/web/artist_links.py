"""Artist navigation uses local credits or an explicit provider identity."""
from collections.abc import Mapping
from jinja2 import pass_context
from yt_playlist.util.navigation import artist_credit_links


def navigation(artists):
    @pass_context
    def links(context, subject, album=False):
        get = subject.get if isinstance(subject, Mapping) else lambda field: getattr(subject, field, None)
        values = dict(name=get('artist') or '', identity=get('artist_id'),
            browse=get('artist_browse_id') or get('artist_browse'),
            video=None if album else get('video_id') or get('videoId'),
            album=(get('browse') or get('browse_id') or get('album_browse')) if album else None,
            credits=tuple((row.get('name'), row.get('id') or row.get('browseId'))
                          for row in get('artists') or () if isinstance(row, Mapping) and row.get('name')))
        request = context.get('request')
        cache = None
        if request is not None:
            cache = getattr(request.state, 'artist_links', None)
            if cache is None:
                cache = request.state.artist_links = {}
        key = tuple(values.values())
        if cache is not None and key in cache:
            return cache[key]
        albums = getattr(request.state, 'album_artist_credits', {}) if request is not None else {}
        videos = getattr(request.state, 'video_artist_credits', {}) if request is not None else {}
        identities = getattr(request.state, 'artist_identities', {}) if request is not None else {}
        stored = get('artist_credits')
        if stored is None:
            stored = albums.get(values['album']) if album else videos.get(values['video'])
        result = artist_credit_links(artists.navigation(**values,
            stored=stored, artist_name=identities.get(values['identity'])))
        if cache is not None:
            cache[key] = result
        return result

    return links


def _field(subject, *names):
    getter = subject.get if isinstance(subject, Mapping) else lambda field: getattr(subject, field, None)
    for name in names:
        value = getter(name)
        if value is not None:
            return value
    return None


def preload(request, artists, *, tracks=(), albums=(), artist_ids=()):
    """Batch-load track, album, and direct artist credits onto request.state before rendering."""
    if request is None or artists is None:
        return
    videos_to_load = [
        vid for track in tracks
        if _field(track, 'artist_credits') is None and _field(track, 'artist_id') is None
        and (vid := (_field(track, 'video_id', 'videoId')))
    ]
    albums_to_load = [
        browse for album in albums
        if _field(album, 'artist_credits') is None and _field(album, 'artist_id') is None
        and (browse := _field(album, 'browse', 'browse_id', 'album_browse'))
    ]
    ids_to_load = [
        *[aid for item in tracks if (aid := _field(item, 'artist_id')) is not None],
        *[aid for item in albums if (aid := _field(item, 'artist_id')) is not None],
        *[aid for aid in artist_ids if aid is not None],
    ]
    if videos_to_load and hasattr(artists, 'video_credits_many'):
        existing = getattr(request.state, 'video_artist_credits', None)
        target = existing if isinstance(existing, dict) else {}
        target.update(artists.video_credits_many(videos_to_load))
        request.state.video_artist_credits = target
    if albums_to_load and hasattr(artists, 'album_navigation_credits'):
        existing = getattr(request.state, 'album_artist_credits', None)
        target = existing if isinstance(existing, dict) else {}
        target.update(artists.album_navigation_credits(albums_to_load))
        request.state.album_artist_credits = target
    if ids_to_load and hasattr(artists, 'artist_names_many'):
        existing = getattr(request.state, 'artist_identities', None)
        target = existing if isinstance(existing, dict) else {}
        target.update(artists.artist_names_many(ids_to_load))
        request.state.artist_identities = target


def radio_navigation(state, artists):
    """Attach exact credits to the bounded, currently proposed Radio songs."""
    if not state.get('directions'):
        return state
    batch_credits = getattr(artists, 'video_credits_many', None)
    videos = [value.get('video_id') or value.get('videoId')
              for branch in state['directions'] for value in branch['tracks']
              if value.get('artist_credits') is None and (value.get('video_id') or value.get('videoId'))]
    credits_by_video = batch_credits(videos) if (batch_credits and videos) else None
    links, cache = navigation(artists), {}

    def song(value):
        vid = value.get('video_id') or value.get('videoId')
        key = vid, value.get('artist')
        if key not in cache:
            subject = (value if credits_by_video is None or value.get('artist_credits') is not None or not vid
                       else {**value, 'artist_credits': credits_by_video.get(vid, [])})
            cache[key] = links({}, subject)
        return {**value, 'artist_links': cache[key]}

    return {**state, 'directions': [{**branch, 'tracks': [song(value) for value in branch['tracks']]}
                                   for branch in state['directions']]}
