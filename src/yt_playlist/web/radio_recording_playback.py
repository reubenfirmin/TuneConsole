"""Radio's ordinary playlist transport, independent of where audio is stored.

The candidate and direction models remain the same as native session recovery.
New sessions save recordings. MusicAPI resolves an available copy of each
recording when the shared player dispatches it.
"""
from datetime import date
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from random import randrange
from uuid import uuid4
import logging
import json

from yt_playlist.core.music_api_contract import PlayMusic, TrackSelection
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.library.recording_playlists import save_generated
from yt_playlist.library.playback_sources import playlist_sources
from yt_playlist.library.playback_context import actual_entry, matching_occurrence, normalize_playlist_id, observation
from yt_playlist.library.playlist_metadata import versioned_title
from yt_playlist.rec import choice_evidence, radio_tuning, radio_rotation
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.rec.radio_directions import RadioDirections
from yt_playlist.rec.radio_startup import eligible_seeds
from yt_playlist.web.radio_projection import history_tracks, upcoming_tracks
from yt_playlist.web.radio_state import Phase, Session

logger = logging.getLogger(__name__)


class RecordingRadioPlayback:
    def __init__(self, store, music, policy, now_fn, schedule_directions, dispatch_update=None, *,
                 operation=None, lock=None):
        self.store, self.music, self.policy, self.now_fn = store, music, policy, now_fn
        self.schedule_directions = schedule_directions
        self.dispatch_update = dispatch_update
        self.operation = operation
        self.lock = lock

    @contextmanager
    def _session_lock(self):
        with (self.operation if self.operation is not None else nullcontext()), (
                self.lock if self.lock is not None else nullcontext()):
            yield

    def resolve_seed(self, seed_key=None, *, video_id=None, menu_id=None):
        seed = (self.store.radio_catalog.recording_details([seed_key]).get(seed_key) if seed_key else
                self.store.radio_catalog.details([video_id]).get(video_id) if video_id else None)
        if seed is None:
            raise ValueError('Choose a currently playable On Air song.')
        seeds = eligible_seeds(self.store, [seed], self.now_fn(), automatic=bool(menu_id))
        if not seeds:
            raise ValueError('Choose a currently playable On Air song.')
        return seeds[0]

    def seed_title(self, local_date=None):
        day = date.fromisoformat(local_date) if local_date else date.fromtimestamp(self.now_fn())
        return versioned_title(self.store, f'Radio Session · {day.isoformat()}')

    def save_seed_playlist(self, seed_key=None, *, video_id=None, menu_id=None):
        """Save the clicked recording as the session's one-song ordinary playlist.

        Runs on the coordinator. The later launch adopts this exact playlist
        instead of saving another one, so a seed has one local and one provider
        playlist from the first navigation onward.
        """
        seed = self.resolve_seed(seed_key, video_id=video_id, menu_id=menu_id)
        pid = save_generated(self.store, self.music(), self.seed_title(), [seed], now=self.now_fn())
        saved = self.store.playlists.device_playlist(pid)
        return {'playlist_id': pid, 'occurrence_id': saved['entries'][0]['id'],
                'recording_id': seed['recording_id']}

    def seed_entry(self, seed_key=None, *, video_id=None, menu_id=None):
        """Resolve only the selected recording's audio, without preparing a session.

        Dispatch comes FIRST: resolve the known song and send Play without
        awaiting a saved playlist, version graph or recommendation inputs.
        Preparation then runs independently in its worker. It must never wait
        for a playing report or extension completion; commands are one-way.
        """
        seed = self.resolve_seed(seed_key, video_id=video_id, menu_id=menu_id)
        api = self.music()
        # Use the same recording/source policy as the eventual ordinary On Air
        # occurrence. No catalog-wide version policy or playlist is needed.
        sources = playlist_sources({'sources': api.repository.sources(seed['recording_id']),
            'source_pin_id': None, 'playback_source_policy': None, 'on_air': True})
        entry = api.select(TrackSelection(track_id=seed['recording_id']), sources=sources)[2]
        return {**entry, 'recordingKey': seed['key'], 'generated': True}

    def _adoptable_seed_playlist(self, playlist_id, seeds):
        """The seed's own one-song playlist, only while it still is exactly that."""
        if type(playlist_id) is not int or len(seeds) != 1:
            return None
        saved = self.store.playlists.device_playlist(playlist_id)
        if (not saved or len(saved['entries']) != 1
                or saved['entries'][0]['recording_id'] != seeds[0].get('recording_id')):
            return None
        playlist = self.store.playlists.get_playlist(playlist_id)
        if playlist is None:
            return None
        return {'id': playlist_id, 'title': playlist.title}

    def start(self, seed_key=None, *, video_id=None, playlist_id=None, menu_id=None, local_date=None,
              seed_started=False, adopt_playlist_id=None):
        from yt_playlist.rec.radio_restored import RestoredCandidates

        # Save the known seed without loading recommendation inputs. The launch
        # job schedules successors and streams after publication, independently
        # of YouTube output or whether the HTTP response reaches the browser.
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
            # Charge the seed's allocation when we issue the app queue, just
            # like each successor. Read only these requested recordings: cold
            # launch must not wait for the full recommendation model. Later
            # listens can change novelty facts, never this issued allocation.
            facts = self.store.radio_catalog.rotation_facts([track['key'] for track in seeds])
            for track in seeds:
                track.update(radio_rotation.metadata(facts.get(track['key'])))
                radio_rotation.issue(track)
            candidates.retain(seeds)
            day = date.fromisoformat(local_date) if local_date else date.fromtimestamp(self.now_fn())
            title = versioned_title(self.store, f'Radio Session · {day.isoformat()}')
            adopted = self._adoptable_seed_playlist(adopt_playlist_id, seeds) if playlist_id is None else None
            if adopted is not None:
                title = adopted['title']
            s = Session(candidates, title, phase=Phase.PLAYING)
            s.started_at, s.tracks = self.now_fn(), list(seeds)
            # An adopted seed playlist already exists locally and in YouTube.
            # Never save or create a second one for the same launch.
            s.local_id = (adopted['id'] if adopted is not None else
                          self.music().copy_playlist([playlist_id], title, generated=True)['pid'] if playlist_id is not None
                          else save_generated(self.store, self.music(), title, seeds, now=self.now_fn()))
            if playlist_id is not None:
                self.reconcile(s)
            s.directions = RadioDirections(candidates, seeds[0])
            # Draw once per new session, without waking the lazy candidate model.
            s.directions.active = randrange(len(s.directions.slots))
            s.journal.append(dict(kind='seed', at=s.started_at, menu=menu_id,
                                  recording=seeds[0]['recording_id'], slot=s.directions.active,
                                  tuning=dict(candidates.tuning)))
            s.choices[seeds[0]['key']] = {'id': uuid4().hex,
                'option_id': seeds[0].get('video_id') or seeds[0]['key'], 'menu_id': menu_id or 'direct'}
            # A dispatch request is not a listen. Common listening capture owns
            # plays; its reports do not authorize launch or preparation work.
            return s
        except BaseException:
            candidates.close()
            raise

    def entries(self, s, *, position=0, count=None, playlist=None):
        playlist = self.store.playlists.device_playlist(s.local_id) if playlist is None else playlist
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

    def apply_reconciled(self, s, playlist, details, *, retain=True):
        """Apply pre-fetched playlist membership and catalog details to session state."""
        if playlist is None:
            s.request_stop(reason='missing_device_playlist')
            s.move(Phase.STOPPED)
            return
        original = {track['key']: track for track in s.tracks}
        s.tracks = [{**original.get(row['identity_key'], {}), **details.get(row['identity_key'], {}),
                     'key': row['identity_key'], 'recording_id': row['recording_id'],
                     'video_id': details.get(row['identity_key'], {}).get('video_id'),
                     'title': row['title'], 'artist': row['artist']}
                    for row in playlist['entries']]
        if retain:
            s.candidates.retain(s.tracks)

    def reconcile(self, s):
        """Recover a committed append even if its checkpoint publication was interrupted."""
        playlist = self.store.playlists.device_playlist(s.local_id)
        if playlist is None:
            self.apply_reconciled(s, None, {})
            return
        details = self.store.radio_catalog.recording_details([row['identity_key'] for row in playlist['entries']])
        self.apply_reconciled(s, playlist, details)

    def _index(self, s, occurrence_id):
        playlist = self.store.playlists.device_playlist(s.local_id)
        if playlist is None:
            raise ValueError('Radio playlist no longer exists')
        index = next((i for i, entry in enumerate(playlist['entries']) if entry['id'] == occurrence_id), None)
        if index is None or index >= len(s.tracks):
            raise ValueError('Radio playback occurrence is no longer current')
        return index

    def rotate(self, s, occurrence_id, *, index=None):
        """Move the app-owned playing slot, independently of provider output.

        The shared playlist controller owns occurrence rotation for both local
        and YouTube audio. Its generic queue event calls this domain operation;
        a YouTube report must never call it directly or confirm its completion.
        ``heard`` here is the session's queue timeline, not the listening ledger.
        Actual listening evidence remains owned by common playback capture.
        """
        # The controller resolves membership before taking its state lock.
        # Direct domain callers can resolve the same occurrence themselves.
        index = self._index(s, occurrence_id) if index is None else index
        if s.selected_occurrence_id == occurrence_id:
            s.selected_occurrence_id = None
        s.tracks[index].pop('unplayed', None)
        if index != s.position:
            track = s.tracks[index]
            s.position, s.furthest = index, max(s.furthest, index)
            s.heard.append(track)
            s.observed_video = track['key']
            s.starts[track['key']] = self.now_fn()
            # Starting the seed is not a song change. This session owns the
            # single count used by expiry, live status and saved views.
            if len(s.heard) > 1:
                s.transition += 1
        return index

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
        appended = False
        try:
            with prepared.planning_read() if prepared is not None else nullcontext():
                query = getattr(model, 'version_policy', None)
                versions = query() if callable(query) else self.store.tracks.version_policy()
                while len(s.tracks) < position + 3:
                    with self._session_lock():
                        previous = self._selection_state(s)
                        view = s.candidate_view()
                    # Selection can be slow. Never hold Radio's foreground lock or
                    # the writer while computing it. Publish only this prepared
                    # recording, rechecking the actual session before appending.
                    track = self.policy.next_track(view)
                    if track is None:
                        break
                    if not self._append_prepared(s, track, previous, versions, dispatch=False):
                        break
                    appended = True
        finally:
            if appended and self.dispatch_update is not None and not s.stop.is_set():
                self.dispatch_update(s)

    @staticmethod
    def _selection_state(s):
        active = s.directions.active if s.directions else None
        branch = s.directions.slots[active] if active is not None else None
        # Advancing the sounding occurrence or replacing another stream does
        # not invalidate a useful choice for this same saved tail. An explicit
        # stream/source change still changes this concrete selection identity.
        return (tuple(track['key'] for track in s.tracks), s.candidates,
                active, branch['id'] if branch else None)

    @finalizer
    def _append_prepared(self, s, track, previous, versions, *, dispatch=True):
        with self._session_lock():
            if s.stop.is_set() or self._selection_state(s) != previous:
                return False
            replay = bool(track.get('_radio_replay'))
            result = self.music().add_recording(s.local_id, TrackSelection(track_id=track['recording_id']),
                                                allow_version_conflict=replay, allow_duplicate=replay,
                                                version_policy=versions)
            if not result['added']:
                self.reconcile(s)
                return False
            s.tracks.append(track)
            if dispatch and self.dispatch_update is not None:
                self.dispatch_update(s)
            return True

    @staticmethod
    def reusable_queued_position(s, slot, branch, track):
        """Reuse an already-queued occurrence only on the active stream without retaining skipped tracks."""
        if slot != s.directions.active:
            return None
        key = track['key']
        queued = next((i for i, saved in enumerate(s.tracks)
                       if i > s.position and saved['key'] == key), None)
        if queued is None:
            return None
        index = branch['tracks'].index(track)
        skipped = {t['key'] for t in branch['tracks'][:index]}
        if any(saved['key'] in skipped for saved in s.tracks[queued + 1:]):
            return None
        return queued

    def select(self, s, proposal_id, menu_id, recording_key=None, *,
               version_policy=None, record_choice=True, resolve_entries=True):
        slot, branch = s.directions.find(proposal_id)
        if menu_id != s.directions.menu_id or branch is None:
            return {'ok': False, 'stale': True}
        if recording_key is None and slot == s.directions.active:
            # Clicking the selected heading makes no new stream choice. Keep
            # its saved tail and any already admitted tuning request intact.
            return {'ok': True, 'unchanged': True}
        tracks = upcoming_tracks(branch['tracks'], history_tracks(s.tracks, s.heard, s.position, s.furthest),
                                 s.tracks[max(0, s.furthest) + 1:],
                                 excluded={t['key'] for t in s.tracks if t.get('unplayed')})
        if recording_key is not None and not any(t['key'] == recording_key for t in tracks):
            return {'ok': False, 'stale': True}
        if not tracks:
            return {'ok': False, 'stale': True}
        stream = recording_key is None
        track = tracks[0] if stream else next(t for t in tracks if t['key'] == recording_key)
        queued = None if stream else self.reusable_queued_position(s, slot, branch, track)
        if stream or queued is None:
            self._discard_future(s, dispatch=False)
        choice_payload = (s.directions.exposure_id, branch['id'], {
            'episode_id': s.episode_id, 'slot': slot, 'recording_id': track['recording_id'],
            **({'recording_key': recording_key} if recording_key else {}),
        })
        if record_choice:
            choice_evidence.safe_respond(self.store, choice_payload[0], 'choice', self.now_fn(),
                option_id=choice_payload[1], details=choice_payload[2])
        s.directions.active = slot
        s.error = s.selection_error = None
        s.choices[track['key']] = {'id': branch['id'], 'menu_id': s.directions.exposure_id}
        if not stream:
            index = branch['tracks'].index(track)
            s.directions.continuation_excluded.update(t['key'] for t in branch['tracks'][:index])
        # Explicitly clicking a song dispatches that recording through the same
        # occurrence and source policy as every other playlist play.
        if not stream and queued is not None:
            # The saved tail is authoritative, including deliberate repeats and
            # source pins. App queue rotation replenishes it normally.
            if resolve_entries:
                entries = self.entries(s, position=queued, count=1)
                s.selected_occurrence_id = entries[0]['occurrenceId']
                return {'ok': True, 'entries': entries}
            playlist = self.store.playlists.device_playlist(s.local_id)
            if playlist and queued < len(playlist['entries']):
                s.selected_occurrence_id = playlist['entries'][queued]['id']
            return {'ok': True, '_entry_position': queued,
                    **({} if record_choice else {'_choice': choice_payload})}
        replay = bool(track.get('_radio_replay'))
        result = self.music().add_recording(s.local_id, TrackSelection(track_id=track['recording_id']),
                                            allow_version_conflict=replay, allow_duplicate=replay,
                                            version_policy=version_policy)
        if result['added']:
            s.tracks.append(track)
        target_pos = len(s.tracks) - 1
        if stream:
            from yt_playlist.core.action_errors import ActionInputError
            ready = getattr(s.candidates, 'model_ready', True)
            blocked = (getattr(s.candidates, 'blocked', ()) or ()) if ready else s.directions.blocked
            muted = (getattr(s.candidates, 'muted', ()) or ()) if ready else ()
            target_len = max(0, s.position) + 3
            future_start = max(0, s.position)
            for extra in tracks[1:]:
                if len(s.tracks) >= target_len:
                    break
                extra_replay = bool(extra.get('_radio_replay'))
                duplicate = (any(row['key'] == extra['key'] for row in s.tracks[future_start:])
                             if extra_replay else any(row['key'] == extra['key'] for row in s.tracks))
                if (extra['key'] in blocked
                        or (extra.get('artist') or '').casefold() in muted
                        or duplicate
                        or (s.tracks and s.tracks[-1]['key'] == extra['key'])):
                    continue
                try:
                    extra_result = self.music().add_recording(
                        s.local_id, TrackSelection(track_id=extra['recording_id']),
                        allow_version_conflict=extra_replay, allow_duplicate=extra_replay,
                        version_policy=version_policy)
                except ActionInputError as exc:
                    if exc.code == 'version_conflict':
                        continue
                    raise
                if extra_result['added']:
                    s.tracks.append(extra)
        selected = None
        if resolve_entries:
            selected = self.entries(s, position=target_pos, count=1)
            if not stream:
                s.selected_occurrence_id = selected[0]['occurrenceId']
        elif not stream:
            playlist = self.store.playlists.device_playlist(s.local_id)
            if playlist and target_pos < len(playlist['entries']):
                s.selected_occurrence_id = playlist['entries'][target_pos]['id']
        if self.dispatch_update is not None:
            self.dispatch_update(s)
        # The selected head is already saved. Replenishment belongs to the
        # reader worker, after the foreground selection releases its lock.
        # Calling fill_forward here would reacquire that lock and perform
        # recommendation work on the foreground writer.
        self.schedule_directions(s)
        if stream:
            # Choosing a heading promises its visible head next. Commit that
            # recording before ordinary exploration can choose another song.
            # The current occurrence and its audio remain untouched.
            return {'ok': True, **({} if record_choice else {'_choice': choice_payload})}
        if resolve_entries:
            return {'ok': True, 'entries': selected}
        return {'ok': True, '_entry_position': target_pos,
                **({} if record_choice else {'_choice': choice_payload})}

    def prepare_tuning(self, s, values):
        """Prepare controls on a reader; each stream computes its own new output."""
        values = radio_tuning.controls(values)
        previous = s.candidates
        if values == previous.tuning:
            return None
        candidates = previous.for_tuning(values)
        shared_publication = candidates is not None
        if candidates is None:
            candidates = RadioCandidates(self.store, self.now_fn(), values)
        try:
            candidates.retain(s.tracks)
            return previous, candidates, shared_publication
        except BaseException:
            if not shared_publication:
                candidates.close()
            raise

    def apply_tuning(self, s, prepared):
        """Publish prepared controls while retaining current playback and history.

        Snapshot at adoption rather than before calculation: audio can advance
        while a model loads. Independent stream jobs replace their previews
        afterward; no all-stream calculation belongs in this writer operation.
        """
        previous, candidates, shared_publication = prepared
        directions = s.directions.snapshot()
        directions.candidates = candidates
        if candidates.tuning['energy'] != previous.tuning['energy'] or directions.energy_start is None:
            directions.energy_start = len(s.heard)
        self._discard_future(s, preserve_selection=True, dispatch=False)
        # prepare_tuning() already hydrated s.tracks off the writer thread;
        # only merge any newly appended references in memory on the writer.
        by_key = getattr(candidates, 'by_key', None)
        by_video = getattr(candidates, 'by_video', None)
        if by_key is not None:
            for track in s.tracks:
                by_key.setdefault(track['key'], track)
                if by_video is not None and (video := track.get('video_id')):
                    by_video.setdefault(video, track)
        s.candidates, s.directions = candidates, directions
        # A tuning copy shares the publication's retain marker with its owner.
        # An independently loaded replacement owns a different publication.
        return previous if not shared_publication else None

    def _discard_future(self, s, *, preserve_selection=False, dispatch=True):
        """Explicit changes keep heard songs and the current occurrence intact."""
        end = max(0, s.position)
        playlist = self.store.playlists.device_playlist(s.local_id)
        if playlist is None or not playlist['entries']:
            return
        if preserve_selection and s.selected_occurrence_id is not None:
            # The listener already chose this exact occurrence. Tuning may run
            # before the generic queue event, including after restart. Preserve
            # that saved prefix without pretending playback has rotated.
            chosen = next((i for i, row in enumerate(playlist['entries'])
                           if row['id'] == s.selected_occurrence_id), None)
            if chosen is not None:
                end = max(end, chosen)
        elif not preserve_selection:
            s.selected_occurrence_id = None
        if end + 1 >= len(s.tracks) or end >= len(playlist['entries']):
            return
        mirror = self.store.playlists.mirror_state(s.local_id)
        if mirror and mirror['mirror_baseline']:
            confirmed = json.loads(mirror['mirror_baseline']).get('items', [])
            native_indices = {item['local_id']: (index, item['video_id']) for index, item in enumerate(confirmed)}
            entries = self.entries(s, position=end + 1, playlist=playlist)
            removed = []
            for offset, index in enumerate(range(end + 1, len(playlist['entries']))):
                item, entry = playlist['entries'][index], entries[offset]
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
                if len(s.edits.recent_states) > 8:
                    del s.edits.recent_states[:-8]
        self.store.playlists.edit_device_playlist(s.local_id, playlist['content_hash'], 'truncate_after',
                                                  occurrence=playlist['entries'][end]['id'])
        s.tracks = s.tracks[:end + 1]
        if dispatch and self.dispatch_update is not None:
            self.dispatch_update(s)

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
            if (state.get('playlist') != normalize_playlist_id(observation(playing)['playlist'])
                    or state.get('account') != account):
                continue
            for item in state.get('occurrences', ()):
                entry = item['entry']
                match = matching_occurrence([{'id': entry['occurrenceId'],
                    'recording_id': entry.get('recordingId'), 'video_id': entry.get('videoId'),
                    'title': entry.get('title'), 'artist': entry.get('artist')}], playing, self.store.tracks)
                if (entry['occurrenceId'] not in present and match is not None
                        and (index is None or index == item['index'])):
                    candidates[entry['occurrenceId']] = item
        if len(candidates) == 1:
            item = next(iter(candidates.values()))
            return {**item, 'entry': actual_entry(item['entry'], playing, self.store.tracks)}
        return None

    def owns_output(self, s, playing, account):
        mirror = self.store.playlists.mirror_state(s.local_id)
        if not mirror or account != mirror['account_id']:
            return False
        # The retained document context is a candidate, not evidence that an
        # unrelated actual song belongs here. observed_entry performs that check.
        actual = observation(playing)
        context = normalize_playlist_id(actual['context_playlist'])
        return bool(normalize_playlist_id(actual['playlist']) == mirror['provider_playlist_id']
                    or context == mirror.get('playlist_scope_id')
                    or context == mirror['provider_playlist_id'])

    def observed_entry(self, s, playing, account):
        """Resolve actual output without requiring publication of our intent."""
        if not self.owns_output(s, playing, account):
            return None
        context_entries = self.store.playlists.playback_context_entries(s.local_id)
        if not context_entries:
            return None
        match = matching_occurrence(context_entries, playing, self.store.tracks)
        if match is None:
            return None
        index = next(i for i, item in enumerate(context_entries) if item['id'] == match['id'])
        resolved = self.entries(s, position=index, count=2 if index + 1 < len(context_entries) else 1)
        result = actual_entry(resolved[0], playing, self.store.tracks)
        if len(resolved) > 1 and resolved[1].get('source') == 'local':
            result['localAfter'] = True
        return result
