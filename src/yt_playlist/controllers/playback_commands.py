"""Complete playback actions over player, library and retained-feedback capabilities."""
import asyncio
import json
import math
import time
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse
from yt_playlist.util.navigation import album_url, playlist_url


class PlaybackCommands:
    def __init__(self, player, accounts, tracks, playlists, recipes, collection, *,
                 radio, work, now, ops, rating, identity, duration, record_next,
                 paused, measure, logger, monotonic=time.monotonic, clients=dict,
                 capture_rating=None):
        self.player, self.accounts, self.tracks = player, accounts, tracks
        self.playlists, self.recipes, self.collection = playlists, recipes, collection
        self.radio, self.work, self.now, self.ops = radio, work, now, ops
        self.rating, self.identity, self.duration, self.record_next = rating, identity, duration, record_next
        self.paused, self.measure, self.logger = paused, measure, logger
        self.monotonic = monotonic
        self.clients = clients
        self.capture_rating = capture_rating

    def admit(self):
        return self.player.begin_playback_intent()

    def native_playlist_entry(self, playing):
        entry = self.native_radio_entry(playing)
        if entry is not None:
            return entry
        if (not playing or not playing.get('output_ready') or playing.get('paused')
                or playing.get('ended') or playing.get('muted') or playing.get('tab_muted')
                or playing.get('brand_known') is not True or not playing.get('playlist_ytm_id')):
            return None
        account = self.identity(playing.get('brand_id') or '')
        if account is None:
            return None
        provider = playing['playlist_ytm_id'].removeprefix('RDAMPL')
        playlist = self.playlists.get_playlist_for_account(account, provider)
        session = getattr(self.radio, 'session', None)
        if playlist is None or session and session.app_owned and session.local_id == playlist.id:
            # On Air's occurrence order and retired-output recovery are owned
            # by its resolver above; ordinary adoption cannot bypass them.
            return None
        occurrence = self.playlists.native_playback_occurrence(playlist.id, provider,
            playing.get('video_id'), index=(playing.get('queue_item') or {}).get('index'), account_id=account)
        if occurrence is None:
            return None
        # The browser already owns the complete saved queue and its metadata.
        # Supply only the confirmed identity it needs to select that entry.
        return {'playlistId': playlist.id, 'occurrenceId': occurrence,
                'source': 'youtube', 'videoId': playing['video_id']}

    def native_radio_entry(self, playing):
        """Identify an already playing On Air occurrence without dispatching audio.

        A YouTube document token survives native playlist transitions. It proves
        ownership of the document, not that the original song is still playing.
        Only its confirmed playlist occurrence can advance the app's queue.
        """
        s = getattr(self.radio, 'session', None)
        if (not playing or not s or not s.app_owned or s.stop.is_set() or s.stopped_by_user
                or not playing.get('output_ready') or playing.get('paused')
                or playing.get('ended') or playing.get('muted') or playing.get('tab_muted')
                or playing.get('brand_known') is not True
                or not playing.get('playlist_ytm_id')):
            return None
        video = playing.get('video_id')
        account = self.identity(playing.get('brand_id') or '')
        if account is None:
            return None
        occurrence = self.playlists.native_playback_occurrence(s.local_id,
            playing['playlist_ytm_id'].removeprefix('RDAMPL'), video,
            index=(playing.get('queue_item') or {}).get('index'), account_id=account)
        if occurrence is None:
            retired = self.radio.recordings.retired_occurrence(s, playing, account)
            if retired:
                return retired['entry']
            # Publication validates commands, not observations. A real song
            # already present in the local queue remains identifiable while
            # its provider edit/readback is pending.
            return self.radio.recordings.observed_entry(s, playing, account)
        index = self.radio.recordings._index(s, occurrence)
        # The observed player owns current identity, including after several
        # missed changes or when a retained browser trails the backend. The
        # source-handoff path still owns execution of local occurrences.
        entry = self.radio.recordings.entries(s, position=index, count=1)[0]
        # Resolving a future dispatch can choose another available source.
        # This exact saved native occurrence is already playing its source.
        return {**entry, 'source': 'youtube', 'videoId': video}

    def status(self, *, reader=None):
        bridge = self.player
        session = self.radio.state(reader=reader) if self.radio is not None else {}
        playing, seen = bridge.now_playing, getattr(bridge, 'now_playing_seen_at', None)
        if playing is not None and seen is not None and self.monotonic() - seen > 8:
            bridge.now_playing = playing = None
            bridge.now_playing_seen_at = None
        if playing is not None:
            playing = {**playing, 'duration': playing.get('duration') if playing.get('duration_verified') else None}
            native_entry = self.native_playlist_entry(playing)
            if native_entry is not None:
                playing['queue_entry'] = native_entry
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
            source = self.collection.playback_source(playing.get('playlist_ytm_id'),
                playing.get('video_id'), playing.get('album_browse_id')) if self.collection else None
            if source:
                url = playlist_url(source['id']) if source['kind'] == 'playlist' else album_url(source['browse'])
                source = dict(kind=source['kind'], title=source['title'], url=url, external=False)
            if session.get('active') and session.get('playlist_id') == playing.get('playlist_ytm_id'):
                source = dict(kind='radio', title=session['title'], url='/#radio', external=False)
            playing = {**playing, 'source': source, 'snapshot_age': max(0, self.monotonic() - seen) if seen else 0}
        resumable = (bridge.resumable_player if bridge.connected and bridge.resumable_player
                     and bridge.resumable_player.get('paused') else None)
        if resumable is not None:
            retained_at = getattr(bridge, 'resumable_player_seen_at', None)
            resumable = {**resumable, 'snapshot_age': max(0, self.monotonic() - retained_at)
                         if retained_at is not None else None}
        return dict(connected=bridge.connected, now_playing=playing, radio_resume=session.get('resume_player'),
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
        return await self._capture_rating(recording, like_status, playing, requested_at,
                                          video=video_id, advance=advance)

    async def rate_recording(self, recording_id, status, *, advance=True, listening_choice=''):
        playing = self.player.now_playing or {}
        requested_at = self.now()
        return await self._capture_rating(recording_id, status, playing, requested_at,
                                          advance=advance, listening_choice=listening_choice)

    async def _capture_rating(self, recording, status, playing, requested_at, **kwargs):
        def capture():
            playback = None
            if playing.get('video_id') and playing.get('brand_known') is True:
                account = self.identity(playing.get('brand_id') or '')
                if account is not None:
                    playback = dict(video_id=playing['video_id'], account_id=account,
                                    playlist=playing.get('playlist_ytm_id'), at=requested_at)
            return self.capture_rating(recording, status, requested_at, playback=playback, **kwargs)
        try:
            # File capture and independent reads never wait for the SQL writer
            # or a provider. The journal wakes projection and delivery itself.
            return await asyncio.to_thread(capture)
        except Exception:
            self.logger.warning('Rating capture failed: recording=%s', recording, exc_info=True)
            return {'ok': False}

    def play(self, url, intent, *, continuation=False, generated=False, playback_id=None,
             playlist_id=None, occurrence_id=None, radio_launch_id=None):
        try:
            query = parse_qs(urlparse(url).query)
            playlist = (query.get('list') or [''])[0].removeprefix('RDAMPL')
            if playlist:
                for pl in self.playlists.get_playlists():
                    if pl.provider_playlist_id == playlist and (self.recipes.get_recipe(pl.playlist_scope_id) or {}).get('media') == 'video':
                        return {'ok': True, 'tv_url': f'/?tv_playlist={pl.id}#tv'}
            video_id = (query.get("v") or [None])[0]
            session = getattr(self.radio, 'session', None)
            inferred_occurrence = False
            if (playback_id and video_id and not playlist
                    and session and session.app_owned and not session.stop.is_set()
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
            if (playback_id and video_id and not playlist and type(playlist_id) is int
                    and type(occurrence_id) is int):
                # On Air appends to its ordinary local playlist one song at a
                # time. Keep that growing mirror in YouTube's Up Next instead
                # of opening a new song-radio queue for each occurrence.
                on_air = bool(session and session.app_owned and session.local_id == playlist_id
                              and not session.stop.is_set())
                clients = self.clients()
                context = None
                try:
                    context = self.playlists.occurrence_playback_context(
                        playlist_id, occurrence_id, video_id, allow_pending_append=on_air)
                    deadline = self.monotonic() + 5
                    while context is None:
                        if inferred_occurrence and (self.radio.session is not session or session.stop.is_set()
                                or not self.player.playback_intent_current(intent)):
                            return {'ok': False}
                        state = self.playlists.mirror_state(playlist_id)
                        attempt = json.loads(state['mirror_attempt']) if state and state['mirror_attempt'] else None
                        # Repair writes still belong to the single worker.
                        # An already prepared context never needs admission to
                        # that worker before sending its playback command.
                        self.work.command(self.playlists.reconcile_mirror, playlist_id, clients,
                            observe_only=bool(state and not state['device_generated']
                                              and attempt and attempt.get('kind') == 'update'))
                        context = self.playlists.occurrence_playback_context(
                            playlist_id, occurrence_id, video_id, allow_pending_append=on_air)
                        connected = bool(state and (state['account_id'] in clients
                                                   or state['account_id'] is None and clients))
                        if context or not inferred_occurrence or not connected or self.monotonic() >= deadline:
                            break
                        # Older players also lack pending-readback retries.
                        # Keep their selected occurrence while repair completes.
                        time.sleep(.15)
                    if context:
                        query['list'] = [context['provider_id']]
                        query['index'] = [str(context['index'])]
                        url = urlunparse(urlparse(url)._replace(query=urlencode(query, doseq=True)))
                except Exception:
                    self.logger.warning('Playback mirror deferred: playlist=%s', playlist_id, exc_info=True)
                if not context:
                    state = self.playlists.mirror_state(playlist_id)
                    if state and (on_air or state['device_generated'] and state['account_id'] is not None):
                        # No navigation has been sent. Let the shared player
                        # retry the existing mirror readback, rather than
                        # replacing Up Next with a bare-song radio queue.
                        # A playlist with no cloud owner uses the ordinary app
                        # queue and must not wait for an account it never had.
                        return {'ok': False, 'pending': True}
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
                if type(playlist_id) is int:
                    # Listening belongs to the complete local playlist, including
                    # when this occurrence opens in a partial YouTube mirror.
                    saved = self.playlists.get_playlist(playlist_id)
                    if saved:
                        frame['playlistContext'] = saved.playlist_scope_id
            if self.player.send_control(frame, intent=intent) is False:
                return {'ok': False, 'error': 'Playback selection changed.'}
            if playback_id:
                self.logger.info(
                    'Playback navigation sent: playback=%s local_playlist=%s occurrence=%s '
                    'video=%s native_playlist=%s native_index=%s',
                    playback_id, playlist_id, occurrence_id, video_id,
                    (query.get('list') or [None])[0], (query.get('index') or [None])[0])
            if video_id:
                self.measure( "start", self.now(), video_id=video_id)
            elif query.get("list"):
                playlist = query["list"][0].removeprefix("RDAMPL")
                for pl in self.playlists.get_playlists():
                    if pl.provider_playlist_id == playlist:
                        self.measure( "start", self.now(), playlist_id=pl.id)
                        break
            return {"ok": True, "playback_id": playback_id} if 'playbackId' in frame else {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def mirror_rating(self, action, video_id, like_status, account_id, *, advance=True):
        # The API confirms the exact YouTube source/account even if playback has moved on. When it
        # is still playing, also drive Music's native control so its selected thumb follows
        # the saved rating. Radio repairs its saved future before advancing.
        playing = self.player.now_playing or {}
        if self.player.connected and playing.get("video_id") == video_id:
            native_diagnostics = None
            identity = None
            advanced = False
            rated_at = self.now()
            try:
                identities = await asyncio.to_thread(self.accounts.get_accounts)
                identity = next(i for i in identities if i.id == account_id)
                status, body = await self.player.request_control({
                    "type": "rate", "action": action, "videoId": video_id,
                    "likeStatus": like_status, "brandId": identity.brand_account_id or "",
                    "skip": False}, timeout=10)
                result = json.loads(body)
                native_diagnostics = result.get("diagnostics")
                if status != 200 or not result.get("ok"):
                    raise ValueError(result.get("error") or "Player command failed")
                current = self.player.now_playing or {}
                advanced = result.get('advanced') is True or bool(
                    current.get('video_id') and current['video_id'] != video_id
                    and current.get('brand_known') is True
                    and (current.get('brand_id') or '') == (identity.brand_account_id or ''))
            except Exception:
                self.logger.warning("rating saved but native thumb update failed: video=%s diagnostics=%s",
                               video_id, json.dumps(native_diagnostics, ensure_ascii=True)[:4000], exc_info=True)
            # A missing native rating control must not prevent the requested
            # skip after the exact song's dislike has already been saved.
            if advance and like_status == "DISLIKE" and identity is not None:
                try:
                    if advanced:
                        # The browser can report the exit before confirming the
                        # native thumb. Retain the request time for inference.
                        await asyncio.to_thread(self.record_next, identity.id, video_id, playing.get('position'),
                                                None, playing.get('playlist_ytm_id'), rated_at, rating_advance=True)
                    else:
                        skipped = await self.skip(video_id, brand_id=identity.brand_account_id or "",
                                                  rating_advance=True)
                        if not skipped.get("ok"):
                            raise ValueError(skipped.get("error") or "The player did not advance")
                except Exception:
                    self.logger.warning("rating saved but skip failed: video=%s", video_id, exc_info=True)
        return {"ok": True}

    async def skip(self, video_id, *, brand_id=None, rating_advance=False):
        playing = dict(self.player.now_playing or {})
        if not self.player.connected or playing.get('video_id') != video_id:
            return {'ok': False}
        if (brand_id is not None and playing.get('brand_known') is True
                and (playing.get('brand_id') or '') != brand_id):
            return {'ok': False, 'error': 'Player account is unavailable or different'}
        if brand_id is None and playing.get('brand_known') is True:
            brand_id = playing.get('brand_id') or ''
        if brand_id is not None and getattr(self.player, 'account_bound_next', None) is not True:
            return {'ok': False, 'error': 'Update the TuneConsole extension before skipping for this account'}
        # Dispatch intent only. The extension validates the actual player,
        # captures its Next event and executes the command. Its independent
        # playback observations advance the saved session and browser queues.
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
        playing = self.player.now_playing or self.player.resumable_player
        if not playing or playing.get('video_id') != video_id:
            return {'ok': False}
        frame = {'type': 'playpause', 'action': 'seek', 'videoId': video_id, 'position': position}
        if playlist := playing.get('playlist_ytm_id'):
            frame['playlist'] = playlist
        if (index := (playing.get('queue_item') or {}).get('index')) is not None:
            frame['queueIndex'] = index
        try:
            status, body = await self.player.request_control(frame, timeout=5)
            result = json.loads(body)
            actual = result.get('position')
            if (status == 200 and result.get('ok') and result.get('videoId') == video_id
                    and isinstance(actual, (int, float)) and not isinstance(actual, bool)
                    and isfinite(actual) and actual >= 0):
                return {'ok': True, 'position': actual}
        except Exception:
            self.logger.info('Track seek was not confirmed: video=%s', video_id, exc_info=True)
        return {'ok': False}

    async def toggle(self, action: str = "toggle", resume: bool = False, videoId: str = "",
                     confirm: bool = False, *, playlist: str | None = None, queue_index: int | None = None):
        if action not in ("toggle", "play", "pause"):
            return {"ok": False, "error": "invalid playback action"}
        frame = {"type": "playpause"}
        if action != "toggle":
            frame["action"] = action
        if resume:
            player = self.player.resumable_player
            if not self.player.connected or not player or not player.get("paused") or not videoId or \
                    player.get("video_id") != videoId:
                return {"ok": False, "error": "Paused player is no longer available"}
            frame.update(resumeOnly=True, videoId=videoId)
        if confirm:
            if action not in ("play", "pause") or not videoId:
                return {"ok": False, "error": "A displayed song and playback action are required"}
            player = self.player.resumable_player if resume else self.player.now_playing
            if not player or player.get("video_id") != videoId:
                return {"ok": False, "error": "The playing song changed. Try again."}
            frame["videoId"] = videoId
            if action == 'play':
                current_playlist = player.get('playlist_ytm_id')
                current_index = (player.get('queue_item') or {}).get('index')
                if playlist is None and queue_index is None:
                    playlist, queue_index = current_playlist, current_index
                elif playlist != current_playlist or queue_index != current_index:
                    return {"ok": False, "error": "The selected playlist entry changed. Try again."}
                if playlist:
                    frame['playlist'] = playlist
                if queue_index is not None:
                    frame['queueIndex'] = queue_index
            paused = action == "pause"
            started = self.monotonic()
            connection_id = self.player.connection_id
            playback_id = player.get('playback_id')
            verify_resume = not paused and self.player.playback_confirmation is True
            if verify_resume:
                self.player.verify_resume(videoId, playback_id, confirmed=False)
            command = asyncio.create_task(self.player.request_control(frame, timeout=5))
            try:
                while True:
                    done, _ = await asyncio.wait({command}, timeout=.05)
                    if done:
                        status, body = command.result()
                        result = json.loads(body)
                        if (status == 200 and result.get("ok") and result.get("paused") is paused
                                and result.get("videoId") == videoId):
                            if verify_resume:
                                self.player.verify_resume(videoId, playback_id, confirmed=True)
                            return {"ok": True, "paused": paused}
                        return {"ok": False, "error": result.get("error") or "Playback was not confirmed",
                                "control_rejected": status == 200 and result.get('ok') is False}
                    # Identified store builds without control acknowledgements report actual media
                    # state. Accept a fresh matching observation, never just a queued send, and
                    # never resend a toggle whose delivery is uncertain. A new connection's
                    # unreported capability must still wait for its native acknowledgement.
                    observed = self.player.now_playing
                    if (self.player.playback_confirmation is False and self.player.connection_id == connection_id
                            and self.player.connected and observed
                            and observed.get("video_id") == videoId and observed.get("paused") is paused
                            and ('playlist' not in frame or observed.get('playlist_ytm_id') == playlist)
                            and ('queueIndex' not in frame or (observed.get('queue_item') or {}).get('index') == queue_index)
                            and (self.player.now_playing_seen_at or 0) > started):
                        return {"ok": True, "paused": paused}
            except Exception:
                self.logger.warning("playback not confirmed: action=%s video=%s", action, videoId, exc_info=True)
                return {"ok": False, "error": "Playback was not confirmed. Open YouTube Music and try again."}
            finally:
                command.cancel()
                try:
                    await command
                except (asyncio.CancelledError, Exception):
                    pass
        try:
            self.player.send_control(frame)
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
