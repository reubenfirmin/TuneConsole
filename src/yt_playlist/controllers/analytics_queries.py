"""Complete analytics queries and commands, independent of HTTP and templates."""
from yt_playlist.rec.ticker import periods as ticker_periods, ticker_rows


class AnalyticsQueries:
    def __init__(self, *, reader, listening, artists, collection, provider,
                 capture, now, album_links=lambda songs, albums: (songs, albums)):
        self.reader, self.listening = reader, listening
        self.artists, self.collection, self.provider = artists, collection, provider
        self.capture, self.now = capture, now
        self.album_links = album_links

    def prepared(self):
        return {'analytics': self.listening.prepared() or {},
                'edition': self.listening.prepared('listening_edition') or {}}

    def encoded(self, key=None):
        return self.listening.encoded('listening_chunk:' + key if key else 'listening_analytics')

    def impressions(self, edition_id, ids):
        edition = self.listening.prepared('listening_edition') or {}
        if edition_id != edition.get('id'):
            return True
        if not isinstance(ids, list) or len(ids) > 4 or any(not isinstance(s, str) for s in ids):
            return False
        stories = edition.get('stories', [])
        signatures = {s['id'] for s in stories}.intersection(ids)
        signatures.update('family:' + s['family'] for s in stories
                          if s['id'] in signatures and s.get('family'))
        if stories and stories[0]['id'] in signatures:
            signatures.add('hero:' + stories[0]['id'])
        capture = self.capture()
        if signatures and capture is not None:
            capture.record('editorial', {'signatures': sorted(signatures)}, self.now())
        return True

    @staticmethod
    def ticker(reader, dim, periods, playlist_sessions=None):
        if dim == 'playlist':
            sessions = playlist_sessions if playlist_sessions is not None else reader.charts.playlist_session_starts()
            windows = {}
            for label, (lo, hi) in periods:
                counts = {}
                for pid, at in sessions:
                    if (lo is None or at >= lo) and (hi is None or at < hi):
                        key = f'@playlist:{pid}'
                        counts[key] = counts.get(key, 0) + 1
                windows[label] = counts
            corpus = reader.charts.corpus_distribution('playlist')
        else:
            corpus, windows = reader.charts.ticker_distributions(dim, periods)
        top_cats = [row['cat'] for row in ticker_rows(corpus, windows)['rows'] if row['high'] > 0][:100]
        prefix = f'@{dim}:'
        top_ids = ([int(cat.removeprefix(prefix)) for cat in top_cats if cat.startswith(prefix)]
                   if dim in ('artist', 'album', 'playlist') else [])
        labels = (reader.charts.album_labels(ids=top_ids) if dim == 'album' and top_ids else
                  reader.charts.playlist_labels(ids=top_ids) if dim == 'playlist' and top_ids else
                  reader.charts.artist_labels(ids=top_ids) if dim == 'artist' and top_ids else {})
        return {'corpus': corpus,
            'windows': windows,
            'browse': reader.charts.album_browse_ids(ids=top_ids) if dim == 'album' and top_ids else {},
            'playlists': {f'@playlist:{pid}': pid for pid in top_ids if f'@playlist:{pid}' in labels} if dim == 'playlist' else {},
            'thumbnails': reader.charts.ticker_thumbnails(dim, ids=top_ids) if dim in ('artist', 'album', 'playlist') and top_ids else {},
            'labels': labels}

    def rankings(self, dimension, days):
        now = self.now()
        with self.reader() as reader:
            if dimension == 'song':
                since = None if days is None else now - days * 86400.
                return {'songs': reader.charts.top_tracks(100, since=since)}

            if dimension == 'playlist':
                if days is not None:
                    periods, close_days, span_days = ticker_periods(None, now, days)
                    min_lo = min((lo for _, (lo, _) in periods if lo is not None), default=None)
                    sessions = reader.charts.playlist_session_starts(since=min_lo)
                else:
                    sessions = reader.charts.playlist_session_starts()
                    earliest = sessions[0][1] if sessions else None
                    periods, close_days, span_days = ticker_periods(earliest, now, days)
                return {'dimension': dimension, 'ticker': self.ticker(reader, dimension, periods, sessions),
                        'close_days': close_days, 'span_days': span_days}

            earliest = None if days is not None else reader.charts.history_bounds()[0]
            periods, close_days, span_days = ticker_periods(earliest, now, days)
            return {'dimension': dimension, 'ticker': self.ticker(reader, dimension, periods),
                    'close_days': close_days, 'span_days': span_days}

    def artist(self, name, browse_id=None, artist_id=None):
        # Explicit IDs take precedence over stale display names. A bad ID must
        # never fall through to another artist with the same name.
        if artist_id is not None:
            canonical = self.artists.get_artist(f'@artist:{artist_id}')
            if canonical is None:
                return None
        elif browse_id:
            identity = self.artists.provider_identity(browse_id)
            canonical = self.artists.get_artist(f'@artist:{identity}') if identity is not None else None
        else:
            identity = self.artists.resolve_exact(name) if name else None
            canonical = self.artists.get_artist(f'@artist:{identity}') if identity is not None else None
            if canonical is None:
                return None
        if canonical:
            name = canonical['name']
            browse_id = canonical['provider_ids'].get('youtube')
        info = self.provider(name, browse_id) if browse_id else None
        if not canonical:
            name = (info or {}).get('name') or name
            if not name:
                return None
        with self.reader() as reader:
            songs = reader.charts.artist_songs(canonical['id'], None) if canonical else []
            collection = reader.collection.artist_albums(canonical['id'], None) if canonical else []
            album_browses = [
                bid for bid in (
                    *(a.get('browse') for a in collection),
                    *(a.get('browse_id') for a in ((info or {}).get('albums') or ())),
                )
                if bid
            ]
            saved_ids = reader.collection.saved_album_ids(browse_ids=album_browses)
            owners = reader.collection.saved_album_owners(browse_ids=album_browses)
            identities = reader.collection.canonical_album_ids(album_browses)
        songs, collection = self.album_links(songs, collection)
        return {'artist': name, 'info': info, 'songs': songs, 'collection': collection,
                'saved_ids': saved_ids, 'saved_owners': owners, 'identities': identities}

class StoryQueries:
    def __init__(self, *, proposals, settings, refresh, paused, mark_viewed=None):
        self.proposals, self.settings = proposals, settings
        self.refresh, self.paused = refresh, paused
        self.mark_viewed = mark_viewed

    def story(self, month):
        story = (self.proposals.get_proposals('trend_rollups') or {}).get('story')
        if not story or story.get('month') != month:
            return None
        if any('groups' in beat or (beat['kind'] == 'personality' and 'audio_plays' not in beat)
               for beat in story['beats']):
            self.refresh()
        return story

    def viewed(self, month):
        if not self.paused():
            if self.mark_viewed is not None:
                self.mark_viewed(month)
            else:
                self.settings.set_setting('recap_viewed_month', month)
