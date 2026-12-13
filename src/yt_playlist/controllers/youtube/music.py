"""Account-scoped YouTube Music operations for the application."""
from yt_playlist.integrations.youtube_music_access import YouTubeProvider
from yt_playlist.util.duration import parse_duration
from yt_playlist.util.matching import track_artist
from yt_playlist.util.music_catalog import release_year, source_fields
from yt_playlist.util.thumbnails import best_thumb


def _tracks(data, *, album_artist=None, include_artwork=True):
    credits = data.get('artists')
    fallback = album_artist or ', '.join(row['name'] for row in credits or [] if row.get('name'))
    for row in data.get('tracks') or []:
        video, title = row.get('videoId'), (row.get('title') or '').strip()
        if video and title:
            yield dict(video=video, title=title, artist=track_artist(row) or fallback,
                       thumbnail=best_thumb(row.get('thumbnail') or row.get('thumbnails')) if include_artwork else None,
                       **source_fields({**row, 'artists': row.get('artists') or credits,
                           **({'year': data['year'], 'year_source': 'get_album.year'}
                              if release_year(data.get('year')) and not release_year(row.get('year')) else {})}))


class YouTubeMusicAccess(YouTubeProvider):
    """Account operations on normalized provider data, shared across features."""

    def search_artists(self, name):
        return self.search(name, filter='artists') or []

    def artist_thumbnail(self, name):
        rows = self.search_artists(name)
        return best_thumb(rows[0].get('thumbnails')) if rows else None

    def artist_artwork(self, name, *, limit=5):
        return [dict(artist=row.get('artist'), title=row.get('title'), browse_id=row.get('browseId'),
                     thumbnail=best_thumb(row.get('thumbnails')))
                for row in self.search_artists(name)[:limit]
                if row.get('resultType') in (None, 'artist')]

    def artist_profile(self, browse_id):
        data = self.get_artist(browse_id)
        shelf = data.get('albums')
        releases = shelf.get('results') if isinstance(shelf, dict) else None
        albums = None
        if isinstance(releases, list) and all(
            isinstance(row, dict) and (row.get('title') or '').strip() and (row.get('browseId') or '').strip()
            for row in releases
        ):
            albums = [dict(title=row['title'], year=row.get('year'), browse_id=row['browseId'],
                           thumbnail=best_thumb(row.get('thumbnails'))) for row in releases]
        return dict(bio=data.get('description'), thumbnail=best_thumb(data.get('thumbnails')),
                    subscribers=data.get('subscribers'), name=data.get('name'), browse_id=browse_id,
                    albums=albums)

    def album_tracks(self, browse_id, *, album_artist=None):
        data = self.get_album(browse_id) or {}
        return data, _tracks(data, album_artist=album_artist, include_artwork=False)

    def radio_tracks(self, video_id):
        data = self.get_watch_playlist(video_id) or {}
        return _tracks(data)

    def home_tracks(self):
        """Return playable rows from the account's Home shelves in provider order."""
        tracks = []
        for shelf in self.get_home() or []:
            contents = shelf.get('contents')
            if not isinstance(contents, list):
                continue
            for row in contents:
                if not isinstance(row, dict) or not row.get('videoId'):
                    continue
                artists = row.get('artists') or []
                tracks.append(dict(video_id=row['videoId'], title=row.get('title') or '',
                                   artist=(artists[0].get('name') or '') if artists else '',
                                   duration=row.get('duration_seconds') or parse_duration(row.get('duration')),
                                   year=release_year(row.get('year')), year_source='get_home.contents.year',
                                   album_browse_id=source_fields(row)['album_browse_id']))
        return tracks
