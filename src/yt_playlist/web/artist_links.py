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
        stored = get('artist_credits')
        result = artist_credit_links(artists.navigation(**values,
            stored=stored if stored is not None else albums.get(values['album'])))
        if cache is not None:
            cache[key] = result
        return result

    return links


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
