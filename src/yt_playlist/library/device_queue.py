"""YouTube playback entry metadata."""
from yt_playlist.util.navigation import track_url


def youtube_entry(video, *, title, artist, album, thumbnail):
    return {'source': 'youtube', 'videoId': video, 'href': track_url(video),
            'title': title, 'artist': artist, 'album': album, 'thumbnail': thumbnail}
