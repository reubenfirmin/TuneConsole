"""Complete playback actions over player, library and retained-feedback capabilities."""
import asyncio
import inspect
import math
import time
from yt_playlist.controllers.youtube.controls import YouTubeControls
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse
from yt_playlist.util.navigation import album_url, playlist_url
from yt_playlist.library.playback_context import (
    actual_entry, matching_album, matching_occurrence, matching_rows, normalize_playlist_id,
)


class PlaybackCommands:
    def __init__(self, player, accounts, tracks, playlists, recipes, collection, *,
                 radio, work, now, ops, rating, identity, duration, record_next,
                 paused, measure, logger, monotonic=time.monotonic, clients=dict,
                 save_rating=None, queue_mirror=None, playlist_playback=None,
                 remember_playback=None, first_mirror=None, youtube=None):
        self.youtube = youtube
        self.controls = YouTubeControls(player, accounts, monotonic)
        self.player, self.tracks = player, tracks
        self.playlists, self.recipes, self.collection = playlists, recipes, collection
        self.radio, self.work, self.now, self.ops = radio, work, now, ops
        self.rating, self.identity, self.duration, self.record_next = rating, identity, duration, record_next
        try:
            self._rating_accepts_brand = 'brand_id' in inspect.signature(rating).parameters
        except (TypeError, ValueError):
            self._rating_accepts_brand = False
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

    def _paused_radio_source(self, session, playing):
        # Music can omit its playlist while paused. The app's retained context
        # and the observed song can identify the return link without supplying
        # a queue entry that could advance playback.
        context = playing.get('playlist_context')
        if (not playing.get('paused') or playing.get('playlist_ytm_id') or not context
                or playing.get('brand_known') is not True):
            return False
        account = self.identity(playing.get('brand_id') or '')
        if account is None:
            return False
        playlist = self.playlists.playback_context_playlist(account, normalize_playlist_id(context))
        return bool(playlist and playlist.id == session.get('local_id')
                    and matching_rows(session['tracks'], playing, self.tracks))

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
            album_match = (matching_album(self.collection, playing, self.tracks,
                                          browse_entries=album_entries, browse_key=album)
                           if self.collection else None)
            if album_match is not None:
                playing['album_entry'] = self._album_entry(album_match, playing)
                album = album_match.get('album_browse_id') or album
            if self.tracks is not None:
                playing['recording_id'] = self.tracks.recording_for_source(playing.get('video_id'))
                duration = self.tracks.duration_for_video(playing.get('video_id'), observed=playing['duration'])
                if type(duration) in (int, float) and math.isfinite(duration) and duration > 0:
                    playing['duration'] = duration
                brand_id = playing.get('brand_id') if playing.get('brand_known') is True else None
                rating = (self.rating(playing.get('video_id'), brand_id=brand_id)
                          if self._rating_accepts_brand and brand_id is not None
                          else self.rating(playing.get('video_id')))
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
            if session.get('active') and (radio_matches or self._paused_radio_source(session, playing)):
                source = dict(kind='radio', title=session['title'], url='/?panel=radio#radio', external=False)
            playing = {**playing, 'source': source, 'snapshot_age': max(0, self.monotonic() - seen) if seen else 0}
        resumable = (resumable_raw if bridge.connected and resumable_raw
                     and resumable_raw.get('paused') else None)
        if resumable is not None:
            resumable = {**resumable, 'snapshot_age': max(0, self.monotonic() - retained_at)
                         if retained_at is not None else None}
        return dict(connected=bridge.connected, now_playing=playing,
            radio_episode=session.get('episode_id') if session.get('active') else None,
            last_end=getattr(bridge, 'last_track_end', None),
            uncertain_end=getattr(bridge, 'last_uncertain_end', None),
            resumable_player=resumable,
            sensor_health=getattr(bridge, 'sensor_health', None), radio=bool(session.get('active')),
            radio_ready=bool(session.get('active') and not session.get('starting')))

    def _desired_next_state(self, video_id, playing, *, account_id=None, playlist=None, queue_index=None):
        if self.playlists is None or not hasattr(self.playlists, 'playback_context_entries'):
            return None
        lookup = dict(playing) if playing and playing.get('video_id') == video_id else {'video_id': video_id}
        if playlist:
            lookup['playlist_ytm_id'] = playlist
        if type(queue_index) is int:
            lookup['queue_item'] = {**(lookup.get('queue_item') or {}), 'index': queue_index}
        account = account_id
        if account is None and lookup.get('brand_known') is True and self.identity is not None:
            account = self.identity(lookup.get('brand_id') or '')
        norm_playlist = normalize_playlist_id(playlist or lookup.get('playlist_ytm_id') or '')
        norm_context = normalize_playlist_id(lookup.get('playlist_context') or '')
        local_id = None
        provider_playlist_id = ''
        mirror = None
        observed = {}

        session = getattr(self.radio, 'session', None)
        if session is not None and not session.stop.is_set() and not getattr(session, 'stopped_by_user', False):
            session_mirror = self.youtube.mirror_state(session.local_id) if self.youtube is not None else None
            recordings = getattr(self.radio, 'recordings', None)
            owns_output = (account is not None and recordings is not None
                           and hasattr(recordings, 'owns_output')
                           and recordings.owns_output(session, lookup, account))
            mirror_pid = normalize_playlist_id((session_mirror or {}).get('provider_playlist_id') or '')
            scope_pid = normalize_playlist_id((session_mirror or {}).get('playlist_scope_id') or '')
            context_match = bool(norm_context and (norm_context == scope_pid or (mirror_pid and norm_context == mirror_pid)))
            playlist_match = bool(norm_playlist and mirror_pid and norm_playlist == mirror_pid)
            if owns_output or playlist_match or context_match:
                local_id = session.local_id
                mirror = session_mirror
                provider_playlist_id = mirror_pid or norm_playlist
                observed = dict(getattr(session, 'observed_slot_videos', None) or {})

        if local_id is None:
            saved = None
            ref = norm_playlist or norm_context
            if account is not None and ref and hasattr(self.playlists, 'playback_context_playlist'):
                saved = self.playlists.playback_context_playlist(account, ref)
            if saved is None and norm_playlist:
                lookup_provider = getattr(self.playlists, 'get_playlist_by_provider_id', None)
                if callable(lookup_provider):
                    saved = lookup_provider(norm_playlist)
            if saved is not None:
                local_id = saved.id
                mirror = self.youtube.mirror_state(local_id) if self.youtube is not None else None
                provider_playlist_id = normalize_playlist_id(
                    (mirror or {}).get('provider_playlist_id') or getattr(saved, 'provider_playlist_id', None) or norm_playlist
                )

        if local_id is None or not provider_playlist_id:
            return None
        context_entries = self.playlists.playback_context_entries(local_id)
        if not context_entries:
            return None
        matched = matching_occurrence(context_entries, lookup, self.tracks)
        if matched is None:
            return None
        current_idx = next((i for i, item in enumerate(context_entries) if item['id'] == matched['id']), None)
        if current_idx is None or current_idx + 1 >= len(context_entries):
            return None
        next_entry = context_entries[current_idx + 1]
        if next_entry.get('source') == 'local' or not next_entry.get('youtube_ids'):
            return None
        projected = (
            self.youtube.projection(mirror)
            if self.youtube is not None and mirror is not None
            else [{'local_id': item['id'], 'video_id': item['youtube_ids'][0]}
                  for item in context_entries if item.get('youtube_ids')]
        )
        if not projected:
            return None
        target_pos = next(
            ((idx, item) for idx, item in enumerate(projected) if item['local_id'] == next_entry['id']),
            None,
        )
        if target_pos is None:
            return None
        target_index, target_item = target_pos
        video_ids = [item['video_id'] for item in projected]
        entry_by_id = {entry['id']: entry for entry in (mirror or {}).get('entries', ())}
        groups = [
            list(dict.fromkeys([
                item['video_id'],
                *(entry_by_id.get(item['local_id'], {}).get('youtube_ids') or ()),
                *(observed.get(item['local_id']) or ()),
            ]))
            for item in projected
        ]
        state = {
            'playlist': provider_playlist_id,
            'videoIds': video_ids,
            'targetVideoId': target_item['video_id'],
            'targetIndex': target_index,
        }
        if any(len(group) > 1 for group in groups):
            state['videoIdGroups'] = groups
        return state

    async def skip(self, video_id, *, brand_id=None, account_id=None, rating_advance=False,
                   playlist=None, queue_index=None):
        playing = dict(self.player.now_playing or {})
        desired_state = None
        if self.player.connected and video_id and self.playlists is not None and hasattr(self.playlists, 'playback_context_entries'):
            try:
                desired_state = await asyncio.to_thread(
                    self._desired_next_state,
                    video_id,
                    playing,
                    account_id=account_id,
                    playlist=playlist,
                    queue_index=queue_index,
                )
            except Exception:
                self.logger.warning('Desired Next resolution deferred: video=%s', video_id, exc_info=True)
        return await self.controls.skip(
            video_id,
            brand_id=brand_id,
            account_id=account_id,
            rating_advance=rating_advance,
            playlist=playlist,
            queue_index=queue_index,
            desired_state=desired_state,
        )

    async def rate(self, action, video_id, like_status=None, *, advance=True, player_target=None):
        playing = self.player.now_playing or {}
        requested_at = self.now()
        if like_status is None:
            rating = await asyncio.to_thread(self.rating, video_id)
            current = rating['status'] if rating else playing.get('likeStatus') if playing.get('video_id') == video_id else None
            want = 'LIKE' if action == 'like' else 'DISLIKE'
            like_status = 'INDIFFERENT' if current == want else want
        recording = await asyncio.to_thread(self.tracks.recording_for_source, video_id) if self.tracks else None
        return await self._save_rating(recording, like_status, playing, requested_at,
                                          video=video_id, advance=advance, player_target=player_target)

    async def rate_recording(self, recording_id, status, *, advance=True, listening_choice='', player_target=None):
        playing = self.player.now_playing or {}
        requested_at = self.now()
        return await self._save_rating(recording_id, status, playing, requested_at,
                                          advance=advance, listening_choice=listening_choice, player_target=player_target)

    async def _save_rating(self, recording, status, playing, requested_at, *, player_target=None, **kwargs):
        def save():
            playback = None
            current = (playing.get('video_id'), playing.get('brand_id') or '')
            if player_target or (current[0] and playing.get('brand_known') is True):
                video, brand = player_target or current
                account = self.identity(brand)
                if player_target:
                    kwargs['player_target'] = (video, account)
                # The player may have advanced while the rating was queued.
                # Only a still-matching snapshot can supply listening evidence.
                if account is not None and current == (video, brand) and playing.get('brand_known') is True:
                    queue_index = (playing.get('queue_item') or {}).get('index')
                    playback = dict(video_id=playing['video_id'], account_id=account,
                                    playlist=playing.get('playlist_ytm_id'),
                                    queue_index=queue_index if type(queue_index) is int else None,
                                    at=requested_at,
                                    position=playing.get('position'), duration=playing.get('duration'))
            result = self.save_rating(recording, status, requested_at, playback=playback, **kwargs)
            if recording and result.get('ok') and self.radio is not None:
                self.radio.record_rating(recording, status, requested_at)
            return result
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
                projected, _ = self.youtube.transfer_projection(session.local_id)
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
                        context = self.youtube.occurrence_playback_context(
                            playlist_id, occurrence_id, video_id, allow_pending_append=on_air)
                    except Exception:
                        self.logger.warning('Playback mirror deferred: playlist=%s', playlist_id, exc_info=True)
                if context:
                    query['list'] = [context['provider_id']]
                    query['index'] = [str(context['index'])]
                    url = urlunparse(urlparse(url)._replace(query=urlencode(query, doseq=True)))
            if inferred_occurrence and (self.radio.session is not session or session.stop.is_set()):
                return {'ok': False}
            saved = (self.playlists.get_playlist(playlist_id)
                     if playback_id and video_id and type(playlist_id) is int else None)
            if self.controls.navigate(url, intent, launch_id=radio_launch_id, continuation=continuation,
                    generated=generated and video_id and (not playlist or playback_id),
                    playback_id=playback_id if video_id else None, album_id=album_id,
                    playlist_scope=saved.playlist_scope_id if saved else None) is False:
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
            return {"ok": True, "playback_id": playback_id} if playback_id and video_id else {"ok": True}
        except Exception:
            self.logger.warning('Playback dispatch failed: video=%s playlist=%s',
                                video_id, playlist_id, exc_info=True)
            return {"ok": False}
