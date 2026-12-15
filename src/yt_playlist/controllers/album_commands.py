"""Album acquisition, complete landing queries and playback actions."""
from collections import OrderedDict
import threading
import time
from urllib.parse import quote
from yt_playlist.controllers.youtube.controls import YouTubeControls

from yt_playlist.core.album_aliases import shareable_album_tracks
from yt_playlist.library.album_fetch import is_owned_youtube_album
from yt_playlist.util.duration import parse_duration
from yt_playlist.util.thumbnails import best_thumb, detail_thumb, is_placeholder_art
from yt_playlist.core.music_api_contract import CreateMusicPlaylist, PlayMusic, TrackSelection


_UNSET = object()
_LIVE_CACHE_MAX = 256
_LIVE_CACHE_TTL_S = 120.0
_LIVE_EMPTY_CACHE_TTL_S = 30.0


def album_rows(album, known, browse):
    return [{**known.get(t.get('video_id'), {}),
        'video_id': t.get('video_id') if t.get('title') else '',
        'title': t.get('title') or 'Unavailable track',
        'available': known.get(t.get('video_id'), {}).get('available') if t.get('title') else 0,
        'artist': t.get('artist') or album.get('artist') or '', 'album': album['title'], 'album_browse': browse,
        'artists': t.get('artists') or album.get('artists') or [],
        'thumbnail': t.get('thumbnail') or album.get('thumbnail'), 'duration': parse_duration(t.get('duration')),
        'genre': known.get(t.get('video_id'), {}).get('genre', ''),
        'year': known.get(t.get('video_id'), {}).get('year') or album.get('year') or '',
        'liked': known.get(t.get('video_id'), {}).get('liked', False),
        'plays': known.get(t.get('video_id'), {}).get('plays')} for t in album.get('tracks') or []]


class AlbumCommands:
    def __init__(self, collection, tracks, charts, genres, reports, notes, ledger, jobs, *,
                 client, fetch, remember, publish, now, paused, respond, present, feedback, feedback_state,
                 prepared, read_notes, player, cover, logger, capture,
                 catalog=lambda browse: None, album_identity=lambda browse: None):
        self.collection, self.tracks, self.charts, self.genres = collection, tracks, charts, genres
        self.reports, self.notes, self.ledger, self.jobs = reports, notes, ledger, jobs
        self.client, self.fetch, self.remember = client, fetch, remember
        self.publish = publish
        self.now, self.paused, self.respond, self.present = now, paused, respond, present
        self.feedback, self.feedback_state, self.prepared = feedback, feedback_state, prepared
        self.read_notes, self.player, self.cover, self.logger = read_notes, player, cover, logger
        self.catalog, self.album_identity = catalog, album_identity
        self.capture = capture
        self._live_cache = OrderedDict()
        self._live_cache_lock = threading.Lock()

    def preload(self, browse):
        album = self.catalog(browse)
        return album, (album is not None or self.collection.has_published_album_tracklist(browse))

    def acquire(self, browse):
        client = self.client(browse)
        if not client or not browse:
            return {}
        provider = getattr(client, '_provider', client)
        get_album = getattr(provider, 'get_album', None)
        fn_identity = getattr(get_album, '__func__', get_album)
        now = time.monotonic()
        with self._live_cache_lock:
            entry = self._live_cache.get(browse)
            if entry is not None:
                cached_fetch, cached_fn, cached_album, expires_at = entry
                if cached_fetch == self.fetch and cached_fn == fn_identity and now < expires_at:
                    self._live_cache.move_to_end(browse)
                    return cached_album
                self._live_cache.pop(browse, None)
        data = self.fetch(client, browse)
        ttl = _LIVE_CACHE_TTL_S if (data and data.get('title')) else _LIVE_EMPTY_CACHE_TTL_S
        with self._live_cache_lock:
            self._live_cache[browse] = (self.fetch, fn_identity, data, time.monotonic() + ttl)
            self._live_cache.move_to_end(browse)
            while len(self._live_cache) > _LIVE_CACHE_MAX:
                self._live_cache.popitem(last=False)
        return data

    def live(self, browse, *, publish=False):
        a = self.acquire(browse)
        if not a or not a.get('title'):
            return None
        if not self.paused():
            (self.publish if publish else self.remember)(browse, a)
        return dict(title=a.get('title'), artist=', '.join(x.get('name', '') for x in a.get('artists') or []),
            artists=a.get('artists') or [],
            audio_playlist_id=a.get('audioPlaylistId'), year=a.get('year'), thumbnail=best_thumb(a.get('thumbnails')),
            tracks=[dict(title=t.get('title'), video_id=t.get('videoId'),
                artist=', '.join(x.get('name', '') for x in t.get('artists') or []),
                artists=t.get('artists') or a.get('artists') or [],
                duration=t.get('duration')) for t in a.get('tracks') or []])

    def prepare(self, browse):
        """Publish a requested album before resolving its playback recordings."""
        album = self.acquire(browse)
        if album and album.get('title') and not self.paused():
            self.publish(browse, album)
        return self.catalog(browse)

    def context(self, browse, opportunity, *, inline=False, opened=False, publish=False,
                preloaded_album=_UNSET, has_published=None):
        if opened and opportunity:
            self.respond(opportunity, 'open', self.now(), option_id=browse)
        album = self.catalog(browse) if preloaded_album is _UNSET else preloaded_album
        registered = album is not None
        try:
            if not registered:
                album = self.live(browse, publish=publish)
        except Exception:
            self.logger.info('album fetch failed for %r (non-fatal)', browse, exc_info=True)
        saved = bool(browse) and browse in self.collection.saved_album_ids(browse_ids=(browse,))
        owned_youtube_album = is_owned_youtube_album(browse)
        owned = saved or owned_youtube_album or registered or self.collection.has_owned_files(browse)
        # First acquisition publishes on the worker before rendering. Ordinary
        # reads of a prepared album need no worker admission.
        library = album['tracks'] if registered else self.charts.album_tracks_detail(browse) if browse else []
        tracks = library if owned else []
        complete = registered or (
            self.collection.has_published_album_tracklist(browse) if has_published is None else bool(has_published))
        fallback = library if complete else tracks if not inline else []
        if fallback and not (album and album.get('title')):
            saved_rows = self.collection.get_saved_albums(browse_id=browse) if browse else ()
            meta = saved_rows[0] if saved_rows else {}
            album = dict(title=meta.get('title') or fallback[0]['album'] or 'Album',
                artist=meta.get('artist') or fallback[0]['artist'], year=meta.get('year'),
                thumbnail=meta.get('thumbnail') or fallback[0]['thumbnail'], tracks=fallback)
        table = (library if complete else tracks) if album else []
        if album and not complete and (not owned or self.paused()):
            known = {t['video_id']: t for t in self.charts.video_tracks_detail(
                [t['video_id'] for t in album.get('tracks') or [] if t.get('video_id')])}
            table = album_rows(album, known, browse)
        if album and complete:
            album = {**album, 'tracks': table}
        cover, mosaic = self.cover(album, tracks)
        editorial = dict(browse_id=browse, title=(album or {}).get('title'), artist=(album or {}).get('artist'))
        if album and not registered and not inline and not self.paused():
            self.notes.capture_request(self.capture, [editorial], self.now(), visible=True)
        if inline:
            companion, recipe = [], None
            notes, album_feedback, genres, active_job, conflict_count = {}, None, [], None, 0
            mosaic = None
        else:
            prepared = self.prepared() or {}
            anchor = next((a for a in prepared.get('items', []) if a['browse_id'] == browse), None)
            companion = anchor.get('companion') or [] if anchor else []
            recipe = None
            if companion:
                oid = None
                try:
                    oid = self.present('mixes', [dict(id='companion', tracks=companion, intent='album_companion',
                        album_browse_id=browse)], self.now(), context=prepared.get('context', {}),
                        window=[browse, opportunity, int(self.now() // 86400)])
                except Exception:
                    self.logger.warning('Companion mix measurement failed', exc_info=True)
                recipe = dict(lane='album_companion', anchor_album=browse, opportunity_id=oid, option_id='companion')
            track_ids = [t['track_id'] for t in table if t.get('track_id') is not None]
            notes = self.read_notes(editorial) if not registered else {}
            album_feedback = self.feedback_state([browse]).get(browse, {}).get('kind')
            genres = sorted(set(self.genres.get_genre_whitelist()) | set(self.genres.all_genres()), key=str.lower)
            active_job = self.jobs.find_active_album(browse)
            conflict_count = (
                self.reports.conflict_count_for_entries(track_ids)
                if hasattr(self.reports, 'conflict_count_for_entries') else
                len(self.reports.unresolved_conflicts_for_entries(track_ids)))
        return dict(album=album, browse_id=browse, tracks=tracks, saved=saved, table_tracks=table,
            saved_owners=self.collection.saved_album_owners(browse).get(browse, []), editorial=editorial,
            notes=notes, opportunity_id=opportunity,
            album_feedback=album_feedback,
            companion=companion, companion_recipe=recipe, is_owned_youtube_album=owned_youtube_album, in_library=owned,
            album_owned=owned_youtube_album or registered,
            artist_href=(album or {}).get('artist_href'),
            play_request=(album or {}).get('play_request') or (
                {'kind': 'album', 'id': identity} if (identity := self.album_identity(browse)) else None),
            can_share=bool(table) and all(t.get('video_id') for t in table),
            library_track_count=len({t['track_id'] for t in library if t.get('track_id') is not None}),
            cover=cover, mosaic=mosaic,
            genres=genres, active_job=active_job, conflict_count=conflict_count)

    def create_playlist(self, browse, name, music):
        album = self.catalog(browse)
        if album is None:
            fetched = self.acquire(browse)
            # This is an admitted user command. Publish its fetched tracklist
            # through the coordinator before resolving recording identities.
            # The details page also publishes a first acquisition before it
            # renders links that require these recording identities.
            self.publish(browse, fetched)
            album = fetched
        if not album:
            raise ValueError('Album not found')
        request = album.get('play_request') or {'kind': 'album', 'id': self.album_identity(browse)}
        entries = music.queue(PlayMusic(**request))
        result = music.create_playlist(CreateMusicPlaylist(name=name or album['title'],
            tracks=[TrackSelection(track_id=entry['recordingId']) for entry in entries]))
        if result['status'] != 'confirmed':
            raise ValueError('Album playlist could not be created')
        return result

    def plays(self, videos):
        return self.track_plays([], videos)['plays']

    def track_plays(self, recording_ids, videos):
        return self.charts.track_play_counts(recording_ids, videos)

    def row(self, browse, *, entry_id=None, video=None):
        album = self.catalog(browse)
        tracks = album['tracks'] if album else self.charts.album_tracks_detail(browse)
        for index, track in enumerate(tracks, 1):
            if (entry_id is not None and track['track_id'] == entry_id
                    or video and track.get('video_id') == video):
                return dict(t=track, idx=index)

    def set_feedback(self, browse, kind, opportunity):
        self.feedback(browse, kind, self.now(), opportunity)

    def admit_play(self):
        return self.player().begin_playback_intent()

    def play_is_current(self, intent):
        return self.player().playback_intent_current(intent)

    def play(self, browse, opportunity, action_id, intent):
        player = self.player()
        if not player.connected:
            raise ValueError('Connect the TuneConsole extension to play this album.')
        album = self.acquire(browse)
        if not player.playback_intent_current(intent):
            return None
        playlist, tracks = album.get('audioPlaylistId'), album.get('tracks') or []
        video = next((t.get('videoId') for t in tracks if t.get('videoId')), None)
        if not playlist or not video:
            raise ValueError('The complete album queue is unavailable. Open its details and try again.')
        if not self.paused():
            self.remember(browse, album)
            if opportunity:
                videos = [t['videoId'] for t in tracks if t.get('videoId')]
                keys_by_vid = (self.tracks.identity_keys_for_videos(videos)
                               if hasattr(self.tracks, 'identity_keys_for_videos') else {})
                self.respond(opportunity, 'choice', self.now(), option_id=browse, action_id=action_id,
                    details=dict(playlist=playlist, video_id=video, tracks=[dict(video_id=vid,
                        key=(keys_by_vid[vid] if vid in keys_by_vid else self.tracks.identity_key_for_video(vid)))
                        for vid in videos]))
                self.ledger.remember_album_playback_context(dict(opportunity_id=opportunity, browse=browse,
                    playlist=playlist, at=self.now(), action_id=action_id, videos=[t['videoId'] for t in tracks if t.get('videoId')]))
        url = 'https://music.youtube.com/watch?v=' + quote(video, safe='') + '&list=' + quote(playlist, safe='')
        if not YouTubeControls(player).navigate(url, intent):
            return None
        thumbnail = best_thumb(album.get('thumbnails'))
        return dict(browse=browse, playlist=playlist, title=album.get('title') or '',
            artist=', '.join(a.get('name', '') for a in album.get('artists') or []),
            thumbnail=detail_thumb(thumbnail) if not is_placeholder_art(thumbnail) else None)

    def share(self, browse):
        if album := self.catalog(browse):
            tracks = album['tracks']
            if not tracks or not all(t.get('video_id') for t in tracks):
                raise ValueError('A share link is not available for every track')
            return album['title'], [t['video_id'] for t in tracks]
        cached = self.collection.cached_album_share(browse)
        if cached and cached['video_ids']:
            return cached['title'], cached['video_ids']
        album = self.acquire(browse)
        tracks = shareable_album_tracks(album)
        if not self.paused():
            self.remember(browse, album)
        return album.get('title'), [t['videoId'] for t in tracks]
