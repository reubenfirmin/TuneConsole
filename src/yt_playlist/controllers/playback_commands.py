"""Complete playback actions over player, library and retained-feedback capabilities."""
import asyncio
import math
import time
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse
from yt_playlist.util.navigation import album_url, playlist_url
from yt_playlist.library.playback_context import actual_entry, matching_rows, matching_album, normalize_playlist_id


class PlaybackCommands:
    def __init__(self, player, accounts, tracks, playlists, recipes, collection, *,
                 radio, work, now, ops, rating, identity, duration, record_next,
                 paused, measure, logger, monotonic=time.monotonic, clients=dict,
                 save_rating=None, queue_mirror=None, playlist_playback=None,
                 remember_playback=None, first_mirror=None):
        self.player, self.accounts, self.tracks = player, accounts, tracks
        self.playlists, self.recipes, self.collection = playlists, recipes, collection
        self.radio, self.work, self.now, self.ops = radio, work, now, ops
        self.rating, self.identity, self.duration, self.record_next = rating, identity, duration, record_next
        self.paused, self.measure, self.logger = paused, measure, logger
        self.monotonic = monotonic
        self.clients = clients
        self.save_rating = save_rating
        self.queue_mirror = queue_mirror
        self.playlist_playback = playlist_playback
        self.remember_playback = remember_playback
        self.first_mirror = first_mirror

    def admit(self, url=None, *, playback_id=None, playlist_id=None):
        intent = self.player.begin_playback_intent()
        if url and playback_id and self.remember_playback is not None:
            video_id = (parse_qs(urlparse(url).query).get('v') or [None])[0]
            if video_id:
                # An independent preparation request may arrive before the
                # dispatch reader finishes. Retain only its known app input;
                # successful send_control below still owns queue scheduling.
                self.remember_playback(playlist_id if type(playlist_id) is int else None,
                                       video_id, playback_id, intent)
        return intent

    def native_playlist_entry(self, playing):
        entry = self.native_radio_entry(playing)
        if entry is not None:
            return entry
        if (not playing or not playing.get('output_ready') or playing.get('paused')
                or playing.get('ended') or playing.get('muted') or playing.get('tab_muted')
                or playing.get('brand_known') is not True):
            return None
        account = self.identity(playing.get('brand_id') or '')
        if account is None:
            return None
        provider = normalize_playlist_id(playing.get('playlist_ytm_id') or '')
        context = normalize_playlist_id(playing.get('playlist_context') or '') or provider
        playlist = self.playlists.playback_context_playlist(account, context) if context else None
        session = getattr(self.radio, 'session', None)
        if playlist is None or session and session.local_id == playlist.id:
            # On Air's occurrence order and retired-output recovery are owned
            # by its resolver above; ordinary adoption cannot bypass them.
            return None
        occurrence = self.playlists.observed_playback_occurrence(playlist.id, playing, account_id=account)
        if occurrence is None:
            return None
        # The browser already owns the complete saved queue and its metadata.
        # Supply only the confirmed identity it needs to select that entry.
        return actual_entry({'playlistId': playlist.id, 'occurrenceId': occurrence}, playing, self.tracks)

    def native_radio_entry(self, playing):
        """Identify an already playing On Air occurrence without dispatching audio.

        A YouTube document token survives native playlist transitions. It proves
        ownership of the document, not that the original song is still playing.
        A saved song match, including native counterparts and other known
        performances, can advance the app's queue without command confirmation.
        """
        s = getattr(self.radio, 'session', None)
        if (not playing or not s or s.stop.is_set() or s.stopped_by_user
                or not playing.get('output_ready') or playing.get('paused')
                or playing.get('ended') or playing.get('muted') or playing.get('tab_muted')
                or playing.get('brand_known') is not True):
            return None
        account = self.identity(playing.get('brand_id') or '')
        if account is None:
            return None
        entry = self.radio.recordings.observed_entry(s, playing, account)
        if entry is not None:
            return entry
        retired = self.radio.recordings.retired_occurrence(s, playing, account)
        return retired['entry'] if retired else None

    def native_album_entry(self, playing):
        """Expose existing album membership without replacing actual identity."""
        match = matching_album(self.collection, playing, self.tracks) if playing and self.collection else None
        return self._album_entry(match, playing) if match is not None else None

    def _album_entry(self, match, playing):
        return actual_entry({'albumId': match['album_id'], 'recordingId': match['recording_id']},
                            playing, self.tracks)

    def status(self, *, reader=None):
        bridge = self.player
        session = self.radio.state(reader=reader) if self.radio is not None else {}
        if hasattr(bridge, 'player_snapshot'):
            playing, seen, resumable_raw, retained_at = bridge.player_snapshot()
        else:
            playing = dict(bridge.now_playing) if bridge.now_playing is not None else None
            seen = getattr(bridge, 'now_playing_seen_at', None)
            resumable_raw = dict(bridge.resumable_player) if getattr(bridge, 'resumable_player', None) is not None else None
            retained_at = getattr(bridge, 'resumable_player_seen_at', None)
        if playing is not None and seen is not None and self.monotonic() - seen > 8:
            if hasattr(bridge, 'expire_now_playing'):
                if bridge.expire_now_playing(seen):
                    playing = None
            else:
                bridge.now_playing = playing = None
                bridge.now_playing_seen_at = None
        if playing is not None:
            playing = {**playing, 'duration': playing.get('duration') if playing.get('duration_verified') else None}
            native_entry = self.native_playlist_entry(playing)
            if native_entry is not None:
                playing['queue_entry'] = native_entry
            album = playing.get('album_browse_id')
            album_entries = self.collection.playback_context_entries(album) if self.collection and album else []
            album_match = matching_album(self.collection, playing, self.tracks) if self.collection else None
            if album_match is not None:
                playing['album_entry'] = self._album_entry(album_match, playing)
                album = album_match.get('album_browse_id') or album
            if self.tracks is not None:
                playing['recording_id'] = self.tracks.recording_for_source(playing.get('video_id'))
                duration = self.tracks.duration_for_video(playing.get('video_id'), observed=playing['duration'])
                if type(duration) in (int, float) and math.isfinite(duration) and duration > 0:
                    playing['duration'] = duration
                rating = self.rating(playing.get('video_id'))
                if rating:
                    playing['likeStatus'] = rating['status']
                if not playing.get('thumbnail') and playing.get('video_id'):
                    thumbnail = self.tracks.thumbnail_for_video(playing['video_id'])
                    if thumbnail:
                        playing['thumbnail'] = thumbnail
            # Descriptive source matching also works for paused/unattached
            # players; command eligibility and audible ownership are separate.
            provider = playing.get('playlist_ytm_id')
            source_provider = provider
            if native_entry is not None:
                saved_playlist = self.playlists.get_playlist(native_entry['playlistId'])
                if saved_playlist is not None:
                    source_provider = saved_playlist.playlist_scope_id
            elif (album_match is not None and type(playing.get('album_context')) is int
                    and playing['album_context'] == album_match['album_id']):
                source_provider = None
            source = self.collection.playback_source(source_provider,
                playing.get('video_id'), album if not album_entries or album_match else None) if self.collection else None
            if source and source['kind'] == 'playlist':
                if native_entry is None or native_entry['playlistId'] != source['id']:
                    members = self.playlists.playback_context_entries(source['id'])
                    if not matching_rows(members, playing, self.tracks):
                        source = None
            source_playlist_id = source['id'] if source and source['kind'] == 'playlist' else None
            if source:
                url = playlist_url(source['id']) if source['kind'] == 'playlist' else album_url(source['browse'])
                source = dict(kind=source['kind'], title=source['title'], url=url, external=False)
            radio_matches = (
                (native_entry is not None
                 and getattr(getattr(self.radio, 'session', None), 'local_id', None) == native_entry['playlistId'])
                or (source_playlist_id is not None and source_playlist_id == session.get('local_id')))
            if session.get('active') and radio_matches:
                source = dict(kind='radio', title=session['title'], url='/#radio', external=False)
            playing = {**playing, 'source': source, 'snapshot_age': max(0, self.monotonic() - seen) if seen else 0}
        resumable = (resumable_raw if bridge.connected and resumable_raw
                     and resumable_raw.get('paused') else None)
        if resumable is not None:
            resumable = {**resumable, 'snapshot_age': max(0, self.monotonic() - retained_at)
                         if retained_at is not None else None}
        return dict(connected=bridge.connected, now_playing=playing,
            resumable_player=resumable,
            sensor_health=getattr(bridge, 'sensor_health', None), radio=bool(session.get('active')),
            radio_ready=bool(session.get('active') and not session.get('starting')))

    async def rate(self, action, video_id, like_status=None, *, advance=True):
        playing = self.player.now_playing or {}
        requested_at = self.now()
        if like_status is None:
            rating = await asyncio.to_thread(self.rating, video_id)
            current = rating['status'] if rating else playing.get('likeStatus') if playing.get('video_id') == video_id else None
            want = 'LIKE' if action == 'like' else 'DISLIKE'
            like_status = 'INDIFFERENT' if current == want else want
        recording = await asyncio.to_thread(self.tracks.recording_for_source, video_id) if self.tracks else None
        return await self._save_rating(recording, like_status, playing, requested_at,
                                          video=video_id, advance=advance)

    async def rate_recording(self, recording_id, status, *, advance=True, listening_choice=''):
        playing = self.player.now_playing or {}
        requested_at = self.now()
        return await self._save_rating(recording_id, status, playing, requested_at,
                                          advance=advance, listening_choice=listening_choice)

    async def _save_rating(self, recording, status, playing, requested_at, **kwargs):
        def save():
            playback = None
            if playing.get('video_id') and playing.get('brand_known') is True:
                account = self.identity(playing.get('brand_id') or '')
                if account is not None:
                    queue_index = (playing.get('queue_item') or {}).get('index')
                    playback = dict(video_id=playing['video_id'], account_id=account,
                                    playlist=playing.get('playlist_ytm_id'),
                                    queue_index=queue_index if type(queue_index) is int else None,
                                    at=requested_at,
                                    position=playing.get('position'), duration=playing.get('duration'))
            return self.save_rating(recording, status, requested_at, playback=playback, **kwargs)
        try:
            return await self.work.to_thread(save)
        except Exception:
            self.logger.warning('Rating save failed: recording=%s', recording, exc_info=True)
            return {'ok': False}

    def play(self, url, intent, *, continuation=False, generated=False, playback_id=None,
             playlist_id=None, occurrence_id=None, album_id=None, radio_launch_id=None):
        video_id = None
        try:
            query = parse_qs(urlparse(url).query)
            playlist = normalize_playlist_id((query.get('list') or [''])[0])
            matched_playlist = None
            if playlist:
                lookup = getattr(self.playlists, 'get_playlist_by_provider_id', None)
                matched_playlist = (lookup(playlist) if lookup is not None else next(
                    (pl for pl in self.playlists.get_playlists() if pl.provider_playlist_id == playlist), None))
                if (matched_playlist is not None
                        and (self.recipes.get_recipe(matched_playlist.playlist_scope_id) or {}).get('media') == 'video'):
                    return {'ok': True, 'tv_url': f'/?tv_playlist={matched_playlist.id}#tv'}
            video_id = (query.get("v") or [None])[0]
            session = getattr(self.radio, 'session', None)
            inferred_occurrence = False
            if (playback_id and video_id and not playlist
                    and session and not session.stop.is_set()
                    and (playlist_id is None or occurrence_id is None)
                    and (playlist_id is None or type(playlist_id) is int and playlist_id == session.local_id)
                    and (occurrence_id is None or type(occurrence_id) is int)
                    and (generated or playlist_id == session.local_id)):
                # A tab can outlive a backend restart. Its player may omit the
                # occurrence IDs, but the active On Air queue still owns them.
                # Require one exact saved source and honor either supplied ID;
                # never guess across playlists or override another occurrence.
                projected, _ = self.playlists.transfer_projection(session.local_id)
                matching = [item for item in projected if item['video_id'] == video_id
                            and (occurrence_id is None or item['local_id'] == occurrence_id)]
                if len(matching) == 1:
                    playlist_id, occurrence_id = session.local_id, matching[0]['local_id']
                    inferred_occurrence = True
            created_context = None
            if (self.first_mirror is not None and playback_id and video_id and not playlist
                    and type(playlist_id) is int and type(occurrence_id) is int):
                # A generated playlist's first song opens the playlist itself,
                # not a one-song Mix. One bounded create (no readback); on a
                # timeout or failure this plays the bare song as before.
                try:
                    created_context = self.first_mirror(playlist_id, occurrence_id, video_id)
                except Exception:
                    self.logger.info('First-song playlist deferred: playlist=%s', playlist_id, exc_info=True)
            if (playback_id and video_id and not playlist and type(playlist_id) is int
                    and type(occurrence_id) is int):
                # On Air appends to its ordinary local playlist one song at a
                # time. Keep that growing mirror in YouTube's Up Next instead
                # of opening a new song-radio queue for each occurrence.
                on_air = bool(session and session.local_id == playlist_id
                              and not session.stop.is_set())
                context = created_context
                if context is None:
                    try:
                        context = self.playlists.occurrence_playback_context(
                            playlist_id, occurrence_id, video_id, allow_pending_append=on_air)
                    except Exception:
                        self.logger.warning('Playback mirror deferred: playlist=%s', playlist_id, exc_info=True)
                if context:
                    query['list'] = [context['provider_id']]
                    query['index'] = [str(context['index'])]
                    url = urlunparse(urlparse(url)._replace(query=urlencode(query, doseq=True)))
            if inferred_occurrence and (self.radio.session is not session or session.stop.is_set()):
                return {'ok': False}
            frame = {"type": "navigate", "url": url}
            if isinstance(radio_launch_id, str) and 1 <= len(radio_launch_id) <= 64:
                frame['radioLaunchId'] = radio_launch_id
            if continuation:
                frame['continuation'] = True
            if generated and video_id and (not playlist or playback_id):
                frame['generatedSelection'] = True
            if playback_id and video_id:
                frame['playbackId'] = playback_id
                if type(album_id) is int and album_id > 0:
                    # This is a document's candidate album, never proof that
                    # later native audio still belongs to that saved album.
                    frame['albumContext'] = album_id
                if type(playlist_id) is int:
                    # Listening belongs to the complete local playlist, including
                    # when this occurrence opens in a partial YouTube mirror.
                    saved = self.playlists.get_playlist(playlist_id)
                    if saved:
                        frame['playlistContext'] = saved.playlist_scope_id
            if self.player.send_control(frame, intent=intent) is False:
                return {'ok': False, 'error': 'Playback selection changed.'}
            mirror_playlist_id = playlist_id if type(playlist_id) is int else None
            on_air_binding = False
            if (self.radio is not None and playback_id and video_id
                    and type(playlist_id) is int and type(occurrence_id) is int):
                # A saved On Air selection is a fresh explicit player intent.
                # Bind that exact app occurrence after dispatch so subsequent
                # appends belong to this Play, without waiting for observations.
                bind = getattr(self.radio, 'bind_playback', None)
                if bind is not None:
                    try:
                        on_air_binding = bind(playlist_id, occurrence_id, video_id, playback_id, intent)
                    except Exception:
                        self.logger.warning('On Air queue binding deferred: playlist=%s',
                                            playlist_id, exc_info=True)
            if (session and not session.stop.is_set()
                    and playlist_id == session.local_id and not on_air_binding):
                # Invalid member IDs cannot attach the old On Air queue through
                # the ordinary playlist mirror callback either. Retain this
                # explicit song as a bare request for a later user save.
                mirror_playlist_id = None
            if self.playlist_playback is not None and type(playlist_id) is int and type(occurrence_id) is int:
                # Only the explicit application selection requests onboarding
                # continuation. The callback schedules its worker and returns;
                # YouTube observations never trigger this preparation.
                try:
                    self.playlist_playback(playlist_id, occurrence_id)
                except Exception:
                    self.logger.warning('Playlist continuation scheduling deferred: playlist=%s',
                                        playlist_id, exc_info=True)
            if self.queue_mirror is not None and playback_id and video_id:
                # Playback is already dispatched. Creating and repairing its
                # complete native queue is independent background work. Retain
                # a bare explicit Play too: a later user-created playlist can
                # attach to that intent without consulting now-playing output.
                try:
                    self.queue_mirror(mirror_playlist_id,
                                      video_id, playback_id, intent)
                except Exception:
                    self.logger.warning('Playback queue scheduling deferred: playlist=%s',
                                        playlist_id, exc_info=True)
            if playback_id:
                self.logger.info(
                    'Playback navigation sent: playback=%s local_playlist=%s occurrence=%s '
                    'video=%s native_playlist=%s native_index=%s',
                    playback_id, playlist_id, occurrence_id, video_id,
                    (query.get('list') or [None])[0], (query.get('index') or [None])[0])
            if video_id:
                self.measure( "start", self.now(), video_id=video_id)
            elif query.get("list"):
                list_id = query["list"][0].removeprefix("RDAMPL")
                pl = matched_playlist if matched_playlist and matched_playlist.provider_playlist_id == list_id else None
                if pl is None:
                    lookup = getattr(self.playlists, 'get_playlist_by_provider_id', None)
                    pl = (lookup(list_id) if lookup is not None else next(
                        (item for item in self.playlists.get_playlists() if item.provider_playlist_id == list_id), None))
                if pl is not None:
                    self.measure("start", self.now(), playlist_id=pl.id)
            return {"ok": True, "playback_id": playback_id} if 'playbackId' in frame else {"ok": True}
        except Exception:
            self.logger.warning('Playback dispatch failed: video=%s playlist=%s',
                                video_id, playlist_id, exc_info=True)
            return {"ok": False}

    async def mirror_rating(self, action, video_id, like_status, account_id, *,
                            advance=True, playlist=None, queue_index=None):
        # The provider API owns persistence for the clicked source/account.
        # Its native thumb/advance is a one-way instruction to that exact
        # target. The extension validates the current player internally; a
        # stale or absent presentation report cannot gate this dispatch, and
        # no completion reply may trigger another playback command.
        if self.player.connected:
            try:
                identities = await asyncio.to_thread(self.accounts.get_accounts)
                identity = next(i for i in identities if i.id == account_id)
                frame = {
                    'type': 'rate', 'action': action, 'videoId': video_id,
                    'likeStatus': like_status, 'brandId': identity.brand_account_id or '',
                    'skip': bool(advance and like_status == 'DISLIKE'),
                }
                if playlist is not None:
                    frame['playlist'] = playlist
                if type(queue_index) is int:
                    frame['queueIndex'] = queue_index
                self.player.send_control(frame)
            except Exception:
                self.logger.warning('Rating saved but native dispatch failed: video=%s',
                                    video_id, exc_info=True)
        return {"ok": True}

    async def skip(self, video_id, *, brand_id=None, rating_advance=False):
        playing = dict(self.player.now_playing or {})
        if not self.player.connected or not video_id:
            return {'ok': False}
        if playing.get('video_id') != video_id:
            playing = {}
        if brand_id is None and playing.get('brand_known') is True:
            brand_id = playing.get('brand_id') or ''
        # Dispatch intent only. The extension validates the actual player,
        # captures its Next event and executes the command. Independent
        # observations update presentation and normal listening history only.
        # Never submit Radio work or wait for a browser reply here: a rating
        # callback can reach this method while the sole writer is occupied.
        frame = {"type": "next", "videoId": video_id}
        if brand_id is not None:
            frame['brandId'] = brand_id
        if rating_advance:
            frame['ratingAdvance'] = True
        if playing.get('playlist_ytm_id'):
            frame['playlist'] = playing['playlist_ytm_id']
        if (index := (playing.get('queue_item') or {}).get('index')) is not None:
            frame['queueIndex'] = index
        return {'ok': self.player.send_control(frame) is not False}

    async def seek(self, video_id, position):
        from math import isfinite

        if not isfinite(position) or position < 0:
            return {'ok': False}
        if not self.player.connected or not video_id:
            return {'ok': False}
        playing = self.player.now_playing or self.player.resumable_player or {}
        frame = {'type': 'playpause', 'action': 'seek', 'videoId': video_id, 'position': position}
        if playing.get('video_id') == video_id:
            self._guard_control(frame, playing)
        # Return dispatch acceptance only. Independent sensor frames own the
        # actual seek position; a command reply must not gate the frontend FIFO.
        return {'ok': self.player.send_control(frame) is not False}

    @staticmethod
    def _guard_control(frame, playing):
        if playing.get('brand_known') is True:
            frame['brandId'] = playing.get('brand_id') or ''
        if playlist := playing.get('playlist_ytm_id'):
            frame['playlist'] = playlist
        if (index := (playing.get('queue_item') or {}).get('index')) is not None:
            frame['queueIndex'] = index

    async def toggle(self, action: str = "toggle", resume: bool = False, videoId: str = "",
                     *, playlist: str | None = None, queue_index: int | None = None):
        if action not in ("toggle", "play", "pause"):
            return {"ok": False, "error": "invalid playback action"}
        if not self.player.connected:
            return {'ok': False}
        if action == 'toggle' and not resume:
            playing = self.player.now_playing
            seen = getattr(self.player, 'now_playing_seen_at', None)
            if playing is not None and seen is not None and self.monotonic() - seen > 8:
                playing = None
            if playing and playing.get('video_id'):
                player = playing
            else:
                resumable = self.player.resumable_player
                if (resumable and resumable.get('video_id') and resumable.get('paused')
                        and resumable.get('ended') is not True):
                    player = resumable
                    resume = True
                else:
                    player = {}
        else:
            player = (self.player.resumable_player if resume else self.player.now_playing) or {}
        video = videoId or player.get('video_id')
        if not video:
            return {'ok': False}
        # Convert a click to an idempotent desired state before dispatch. The
        # extension may retry; replaying a toggle would invert a successful try.
        if action == 'toggle':
            if player.get('video_id') != video:
                return {'ok': False}
            action = 'play' if (player.get('paused') or player.get('resume_unverified') or resume) else 'pause'
        frame = {'type': 'playpause', 'action': action, 'videoId': video}
        if resume:
            frame['resumeOnly'] = True
        # Trust extension execution. A delayed/absent sensor frame cannot gate
        # an explicit action; target guards are enforced by the extension.
        if player.get('video_id') == video:
            self._guard_control(frame, player)
        if playlist is not None:
            frame['playlist'] = playlist
        if queue_index is not None:
            frame['queueIndex'] = queue_index
        # pause-for-tv remains the separate, confirmed all-tab handoff used
        # before local audio, including automatic local continuation.
        return {'ok': self.player.send_control(frame) is not False}
