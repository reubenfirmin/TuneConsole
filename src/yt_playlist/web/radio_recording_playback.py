"""Radio's ordinary playlist transport, independent of where audio is stored.

The candidate and direction models remain the same as native session recovery.
New sessions save recordings. MusicAPI resolves an available copy of each
recording when the shared player dispatches it.
"""
from datetime import date
from contextlib import nullcontext
from copy import copy, deepcopy
from uuid import uuid4
import logging
import json

from yt_playlist.core.music_api_contract import PlayMusic, TrackSelection
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.library.recording_playlists import save_generated
from yt_playlist.library.playback_sources import playlist_sources
from yt_playlist.library.playlist_metadata import versioned_title
from yt_playlist.rec import choice_evidence, radio_tuning
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.rec.radio_directions import RadioDirections
from yt_playlist.rec.radio_startup import eligible_seeds
from yt_playlist.web.radio_projection import history_tracks, upcoming_tracks
from yt_playlist.web.radio_playlist_io import PlaylistPending
from yt_playlist.web.radio_state import Phase, Session

logger = logging.getLogger(__name__)


class RecordingRadioPlayback:
    def __init__(self, store, music, policy, now_fn, schedule_directions, dispatch_update=None, *, operation=None):
        self.store, self.music, self.policy, self.now_fn = store, music, policy, now_fn
        self.schedule_directions = schedule_directions
        self.dispatch_update = dispatch_update
        self.operation = operation

    def seed_entry(self, seed_key=None, *, video_id=None, menu_id=None):
        """Resolve only the selected recording's audio, without preparing a session.

        Playback comes FIRST: the shared player must confirm this seed playing
        before start() saves a playlist, reads the version graph, creates a
        YouTube mirror, or loads any recommendation inputs. A known song does
        not need any of that work to play. Keep this boundary even when those
        operations appear cheap on an already prepared test library.
        """
        seed = (self.store.radio_catalog.recording_details([seed_key]).get(seed_key) if seed_key else
                self.store.radio_catalog.details([video_id]).get(video_id) if video_id else None)
        if seed is None:
            raise ValueError('Choose a currently playable On Air song.')
        seeds = eligible_seeds(self.store, [seed], self.now_fn(), automatic=bool(menu_id))
        if not seeds:
            raise ValueError('Choose a currently playable On Air song.')
        api = self.music()
        # Use the same recording/source policy as the eventual ordinary On Air
        # occurrence. No catalog-wide version policy or playlist is needed.
        sources = playlist_sources({'sources': api.repository.sources(seed['recording_id']),
            'source_pin_id': None, 'playback_source_policy': None, 'on_air': True})
        entry = api.select(TrackSelection(track_id=seed['recording_id']), sources=sources)[2]
        return {**entry, 'recordingKey': seed['key'], 'generated': True}

    def start(self, seed_key=None, *, video_id=None, playlist_id=None, menu_id=None, local_date=None,
              seed_started=False):
        from yt_playlist.rec.radio_restored import RestoredCandidates

        # Save the known seed without loading recommendation inputs. Its first
        # playing acknowledgement starts successor and stream preparation.
        candidates = RestoredCandidates(self.store, self.now_fn, {}, RadioCandidates, initial_queue=True)
        try:
            if playlist_id is not None:
                seeds = self.store.radio_catalog.playlist_queue(playlist_id) or []
            else:
                seed = (self.store.radio_catalog.recording_details([seed_key]).get(seed_key) if seed_key else
                        self.store.radio_catalog.details([video_id]).get(video_id) if video_id else None)
                # The clicked offer was checked before dispatch. Its own new
                # listen can now cross the automatic-suggestion rest limit;
                # that must not reject the song already sounding (#2003).
                seeds = eligible_seeds(self.store, [seed] if seed else candidates.seed_offer(1), self.now_fn(),
                                       automatic=seed is None or bool(menu_id) and not seed_started)
            if not seeds:
                raise ValueError('Choose a currently playable On Air song.')
            candidates.retain(seeds)
            day = date.fromisoformat(local_date) if local_date else date.fromtimestamp(self.now_fn())
            title = versioned_title(self.store, f'Radio Session · {day.isoformat()}')
            s = Session(None, candidates, None, title, app_owned=True, phase=Phase.PLAYING)
            s.started_at, s.tracks, s.selected = self.now_fn(), list(seeds), list(seeds)
            s.local_id = (self.music().copy_playlist([playlist_id], title, generated=True)['pid'] if playlist_id is not None
                          else save_generated(self.store, self.music(), title, seeds, now=self.now_fn()))
            if playlist_id is not None:
                self.reconcile(s)
            s.directions = RadioDirections(candidates, seeds[0])
            s.choices[seeds[0]['key']] = {'id': uuid4().hex,
                'option_id': seeds[0].get('video_id') or seeds[0]['key'], 'menu_id': menu_id or 'direct'}
            # A dispatch request is not a listen. The player reports the saved
            # occurrence after audio starts; common listening capture owns plays.
            s.playback_confirmed = True
            return s
        except BaseException:
            candidates.close()
            raise

    def entries(self, s, *, position=0, count=None):
        playlist = self.store.playlists.device_playlist(s.local_id)
        if playlist is None:
            raise ValueError('Radio playlist no longer exists')
        selected = playlist['entries'][position:] if count is None else playlist['entries'][position:position + count]
        api = self.music()
        # Seed playlists use one ordered read of all occurrences and sources.
        # The ordinary continuation resolves just its one next occurrence.
        queue = api.queue(PlayMusic(kind='playlist', id=s.local_id)) if count is None else None
        result = []
        for index, occurrence in enumerate(selected, start=position):
            entry = queue[index] if queue is not None else api.playlist_source(s.local_id, occurrence['id'])
            if entry is None:
                # Preserve occurrence identity so the shared player can quietly
                # retry source resolution and skip unavailable audio at dispatch.
                entry = {'recordingId': occurrence['recording_id'], 'playlistId': s.local_id,
                         'occurrenceId': occurrence['id'], 'title': occurrence['title'],
                         'artist': occurrence['artist'], 'generated': True}
            result.append({**entry, 'recordingKey': occurrence['identity_key'],
                           'radio': {'episode_id': s.episode_id}})
        return result

    def reconcile(self, s):
        """Recover a committed append even if its checkpoint publication was interrupted."""
        playlist = self.store.playlists.device_playlist(s.local_id)
        if playlist is None:
            s.request_stop(reason='missing_device_playlist')
            s.move(Phase.STOPPED)
            return
        original = {track['key']: track for track in s.tracks}
        details = self.store.radio_catalog.recording_details([row['identity_key'] for row in playlist['entries']])
        s.tracks = [{**original.get(row['identity_key'], {}), **details.get(row['identity_key'], {}),
                     'key': row['identity_key'], 'recording_id': row['recording_id'],
                     'video_id': details.get(row['identity_key'], {}).get('video_id'),
                     'title': row['title'], 'artist': row['artist']}
                    for row in playlist['entries']]
        s.selected = list(s.tracks)
        s.candidates.retain(s.tracks)

    def reconcile_if_needed(self, s):
        playlist = self.store.playlists.device_playlist(s.local_id)
        if playlist is None:
            raise ValueError('Radio playlist no longer exists')
        if [row['identity_key'] for row in playlist['entries']] != [track['key'] for track in s.tracks]:
            self.reconcile(s)

    def _index(self, s, occurrence_id):
        playlist = self.store.playlists.device_playlist(s.local_id)
        if playlist is None:
            raise ValueError('Radio playlist no longer exists')
        index = next((i for i, entry in enumerate(playlist['entries']) if entry['id'] == occurrence_id), None)
        if index is None or index >= len(s.tracks):
            raise ValueError('Radio playback occurrence is no longer current')
        return index

    def observe(self, s, occurrence_id, *, prepare=True):
        index = self._index(s, occurrence_id)
        s.tracks[index].pop('unplayed', None)
        if index != s.position:
            first_seed_report = s.position < 0 and index == 0
            seed_menu_ready = first_seed_report and any(s.directions.slots)
            track = s.tracks[index]
            s.position, s.furthest = index, max(s.furthest, index)
            s.heard.append(track)
            s.observed_video = track['key']
            s.starts[track['key']] = self.now_fn()
            # Starting the seed is not a song change. This session owns the
            # single count used by expiry, live status and saved views.
            if len(s.heard) > 1:
                s.transition += 1
            # A menu already planned from this seed is still current at its
            # first playback report. If planning is underway, the worker sees
            # the changed history and retries its one unpublished snapshot.
            if prepare and not seed_menu_ready:
                self.schedule_directions(s)
        return index

    def advance(self, s, occurrence_id, *, unplayed=False):
        index = self._index(s, occurrence_id)
        if unplayed:
            track = s.tracks[index]
            # Keep the saved occurrence for retry identity, but never infer a
            # listen from crossing it. The existing checkpoint retains this.
            if not any(heard['key'] == track['key'] for heard in s.heard):
                track['unplayed'] = True
        elif index >= s.position:
            # A late repeated end for a prior occurrence cannot rewind the
            # current song or insert that old song into heard history again.
            index = self.observe(s, occurrence_id)
        if index + 1 < len(s.tracks):
            # Playback uses the committed successor first. Its playing report
            # replenishes the window; neither feedback nor picking belongs on
            # this transition's critical path, including after restart.
            return self.entries(s, position=index + 1, count=1)
        if s.exhausted:
            return []
        # A continuation serves saved output; it never computes recommendations
        # while holding the foreground operation lock. Keep this occurrence
        # pending until the reader worker has saved its successor.
        self.schedule_directions(s)
        raise PlaylistPending('Radio successor is being prepared')

    def fill_forward(self, s, position):
        """Keep current plus two, using the ordinary picker one song at a time.

        This is a recording window, independent of audio storage. YouTube gets
        its exact projection; local-only songs keep their place in the app queue.
        Committing a successor never marks it heard or expires the active stream.
        """
        if len(s.tracks) >= position + 3:
            return
        from yt_playlist.rec.radio_restored import RestoredCandidates

        model = s.candidates.planning_model() if isinstance(s.candidates, RestoredCandidates) else s.candidates
        prepared = getattr(model, 'prepared', None)
        # Successive picks share catalog facts, not rankings. Each pick sees the
        # preceding saved recording, and every append retains its revision check.
        with prepared.planning_read() if prepared is not None else nullcontext():
            query = getattr(model, 'version_policy', None)
            versions = query() if callable(query) else self.store.tracks.version_policy()
            while len(s.tracks) < position + 3:
                with self.operation if self.operation is not None else nullcontext():
                    previous = self._selection_state(s)
                    view = s.candidate_view()
                # Selection can be slow. Never hold Radio's foreground lock or
                # the writer while computing it. Publish only this prepared
                # recording, rechecking the actual session before appending.
                track = self.policy.next_track(view)
                if track is None:
                    with self.operation if self.operation is not None else nullcontext():
                        if not s.stop.is_set() and self._selection_state(s) == previous:
                            s.exhausted = True
                    return
                if not self._append_prepared(s, track, previous, versions):
                    return

    @staticmethod
    def _selection_state(s):
        return (tuple(track['key'] for track in s.tracks), s.position, s.candidates,
                s.directions.menu_id if s.directions else None,
                s.directions.active if s.directions else None)

    @finalizer
    def _append_prepared(self, s, track, previous, versions):
        with self.operation if self.operation is not None else nullcontext():
            if s.stop.is_set() or self._selection_state(s) != previous:
                return False
            result = self.music().add_recording(s.local_id, TrackSelection(track_id=track['recording_id']),
                                                version_policy=versions)
            if not result['added']:
                self.reconcile(s)
                return False
            s.tracks.append(track)
            s.selected = list(s.tracks)
            s.exhausted = False
            return True

    def select(self, s, proposal_id, menu_id, recording_key=None):
        slot, branch = s.directions.find(proposal_id)
        if menu_id != s.directions.menu_id or branch is None:
            return {'ok': False, 'stale': True}
        tracks = upcoming_tracks(branch['tracks'], history_tracks(s.tracks, s.heard, s.position, s.furthest),
                                 s.tracks[max(0, s.furthest) + 1:],
                                 excluded={t['key'] for t in s.tracks if t.get('unplayed')})
        if recording_key is not None and not any(t['key'] == recording_key for t in tracks):
            return {'ok': False, 'stale': True}
        if not tracks:
            return {'ok': False, 'stale': True}
        stream = recording_key is None
        track = tracks[0] if stream else next(t for t in tracks if t['key'] == recording_key)
        queued = next((i for i, saved in enumerate(s.tracks)
                       if i > s.position and saved['key'] == recording_key), None)
        if stream or queued is None:
            self._discard_future(s)
        choice_evidence.safe_respond(self.store, s.directions.exposure_id, 'choice', self.now_fn(),
            option_id=branch['id'], details={'episode_id': s.episode_id, 'slot': slot,
                                          **({'recording_key': recording_key} if recording_key else {})})
        s.directions.active = slot
        s.error = s.selection_error = None
        if not stream:
            index = branch['tracks'].index(track)
            s.directions.continuation_excluded.update(t['key'] for t in branch['tracks'][:index])
            s.choices[track['key']] = {'id': branch['id'], 'menu_id': s.directions.exposure_id}
        # Explicitly clicking a song dispatches that recording through the same
        # occurrence and source policy as every other playlist play.
        if not stream and queued is not None:
            # The saved tail is authoritative, including deliberate repeats and
            # source pins. Its playing acknowledgement replenishes it normally.
            return {'ok': True, 'entries': self.entries(s, position=queued, count=1)}
        result = self.music().add_recording(s.local_id, TrackSelection(track_id=track['recording_id']))
        if result['added']:
            s.tracks.append(track)
        s.selected = list(s.tracks)
        # The selected head is already saved. Replenishment belongs to the
        # reader worker, after the foreground selection releases its lock.
        # Calling fill_forward here would reacquire that lock and perform
        # recommendation work on the foreground writer.
        self.schedule_directions(s)
        if stream:
            # Choosing a heading promises its visible head next. Commit that
            # recording before ordinary exploration can choose another song.
            # The current occurrence and its audio remain untouched.
            return {'ok': True}
        position = next(i for i, saved in enumerate(s.tracks) if saved['key'] == recording_key)
        return {'ok': True, 'entries': self.entries(s, position=position, count=1)}

    def tune(self, s, values):
        values = radio_tuning.controls(values)
        previous = s.candidates
        if values == previous.tuning:
            return
        candidates = previous.for_tuning(values)
        shared_publication = candidates is not None
        if candidates is None:
            candidates = RadioCandidates(self.store, self.now_fn(), values)
        try:
            candidates.retain(s.tracks)
            planned = copy(s)
            planned.tracks = s.tracks[:max(0, s.position) + 1]
            planned.selected = list(planned.tracks)
            planned.candidates = candidates
            planned.directions = s.directions.snapshot()
            planned.directions.candidates = candidates
            if values['energy'] != previous.tuning['energy'] or planned.directions.energy_start is None:
                planned.directions.energy_start = len(s.heard)
            self.policy.update_directions(planned.candidate_view(), planned.history_view(), force=True)
            self._discard_future(s)
            s.candidates, s.directions = candidates, planned.directions
        except BaseException:
            if not shared_publication:
                candidates.close()
            raise
        # A tuning copy shares the publication's retain marker with its owner.
        # An independently loaded replacement owns a different publication.
        if not shared_publication:
            previous.close()
        self.schedule_directions(s)

    def _discard_future(self, s):
        """Explicit changes keep heard songs and the current occurrence intact."""
        end = max(0, s.position)
        if end + 1 >= len(s.tracks):
            return
        # Dispatch before replacing the old future, without waiting for a
        # receipt. The companion handles the boundary independently. A delayed
        # or disconnected extension cannot veto the listener's selection;
        # observed playback is reconciled even if the old successor starts.
        if self.dispatch_update is not None:
            self.dispatch_update(s)
        playlist = self.store.playlists.device_playlist(s.local_id)
        mirror = self.store.playlists.mirror_state(s.local_id)
        if mirror and mirror['mirror_baseline']:
            confirmed = json.loads(mirror['mirror_baseline']).get('items', [])
            native_indices = {item['local_id']: (index, item['video_id']) for index, item in enumerate(confirmed)}
            entries = self.entries(s)
            removed = []
            for index in range(end + 1, len(playlist['entries'])):
                item, entry = playlist['entries'][index], entries[index]
                native = native_indices.get(item['id'])
                if native and entry.get('source') == 'youtube' and entry.get('videoId') == native[1]:
                    removed.append({'after': playlist['entries'][index - 1]['id'], 'index': native[0],
                        'item': [item[key] for key in ('id', 'track_source_id', 'recording_id',
                            'recording_reference', 'playback_source_policy', 'source_pin_id')],
                        'entry': entry})
            if removed:
                # Keep the confirmed native tail in the existing recovery
                # document until Music proves it has adopted the replacement.
                # A late native start must still have its own occurrence.
                s.edits.recent_states.append(deepcopy({'at': self.now_fn(),
                    'ids': [item['video_id'] for item in confirmed],
                    'playlist': mirror['provider_playlist_id'], 'account': mirror['account_id'],
                    'occurrences': removed}))
        self.store.playlists.edit_device_playlist(s.local_id, playlist['content_hash'], 'truncate_after',
                                                  occurrence=playlist['entries'][end]['id'])
        s.tracks = s.tracks[:end + 1]
        s.selected = list(s.tracks)

    def retired_occurrence(self, s, playing, account):
        """Identify actual output in a confirmed tail superseded by a choice.

        Several observations may be missed. Adopting the second retired song
        must not depend on having heard its predecessor first.
        """
        playlist = self.store.playlists.device_playlist(s.local_id)
        if playlist is None or not 0 <= s.position < len(playlist['entries']):
            return None
        present = {item['id'] for item in playlist['entries']}
        index = (playing.get('queue_item') or {}).get('index')
        candidates = {}
        for state in s.edits.recent_states:
            if (state.get('playlist') != (playing.get('playlist_ytm_id') or '').removeprefix('RDAMPL')
                    or state.get('account') != account):
                continue
            for item in state.get('occurrences', ()):
                entry = item['entry']
                if (entry['occurrenceId'] not in present
                        and entry.get('videoId') == playing.get('video_id')
                        and (index is None or index == item['index'])):
                    candidates[entry['occurrenceId']] = item
        return next(iter(candidates.values())) if len(candidates) == 1 else None

    def owns_output(self, s, playing, account):
        mirror = self.store.playlists.mirror_state(s.local_id)
        return bool(mirror and account == mirror['account_id'] and
            (playing.get('playlist_ytm_id') or '').removeprefix('RDAMPL') == mirror['provider_playlist_id'])

    def observed_entry(self, s, playing, account):
        """Resolve actual output without requiring publication of our intent."""
        if not self.owns_output(s, playing, account):
            return None
        playlist = self.store.playlists.device_playlist(s.local_id)
        matches = [(index, item) for index, item in enumerate(playlist['entries'])
                   if item['primary_video_id'] == playing.get('video_id')]
        if len(matches) > 1:
            matches = [(index, item) for index, item in matches
                       if index == (playing.get('queue_item') or {}).get('index')]
        if len(matches) != 1:
            return None
        index, _ = matches[0]
        entry = self.entries(s, position=index, count=1)[0]
        return {**entry, 'source': 'youtube', 'videoId': playing['video_id']}

    def adopt_output(self, s, playing):
        """Insert the heard recording before the still-selected future.

        This runs on the frontend writer. It is reconciliation of actual audio,
        never a command to play, and never treats our planned stream as truth.
        """
        video = playing['video_id']
        source = self.store.tracks.observe_track_entry(video, playing.get('title') or video,
            playing.get('artist') or '', thumbnail=playing.get('thumbnail'), now=self.now_fn())
        recording = self.store.tracks.recording_for_source(video)
        playlist = self.store.playlists.device_playlist(s.local_id)
        self.store.playlists.edit_device_playlist(s.local_id, playlist['content_hash'], 'insert_after',
            occurrence=playlist['entries'][max(0, s.position)]['id'],
            added=[(source, recording, None, None, source)])
        self.reconcile(s)
        return self.entries(s, position=max(0, s.position) + 1, count=1)[0]

    def restore_native_occurrence(self, s, occurrence_id, playing, account):
        retired = self.retired_occurrence(s, playing, account)
        if retired is None or retired['entry']['occurrenceId'] != occurrence_id:
            return False
        playlist = self.store.playlists.device_playlist(s.local_id)
        self.store.playlists.edit_device_playlist(s.local_id, playlist['content_hash'], 'restore_after',
            occurrence=playlist['entries'][max(0, s.position)]['id'], added=[retired['item']])
        self.reconcile(s)
        return True
