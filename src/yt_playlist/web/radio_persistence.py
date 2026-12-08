"""Versioned radio checkpoints. Restoring never performs a remote read or write."""
import json
import logging
import threading

from yt_playlist.core import radio_checkpoint
from yt_playlist.core.worker_coordinator import finalizer

from yt_playlist.rec.radio_directions import RadioDirections
from yt_playlist.web.radio_state import Phase, Session

logger = logging.getLogger(__name__)


def decode(state: dict) -> dict:
    """Validate the current checkpoint and restore its lifecycle phase."""
    state = radio_checkpoint.normalize(state)
    state["phase"] = Phase(state["phase"])
    return state


def encode(s: Session) -> str:
    directions = s.directions
    state = {"version": 2, "phase": s.phase.value, "playlist": None, "local_id": s.local_id,
        "identity": None, "title": s.title, "episode_id": s.episode_id, "app_owned": True,
        "started_at": s.started_at, "tracks": s.tracks, "position": s.position, "furthest": s.furthest,
        "heard": s.heard, "transition": s.transition,
        "launch_id": s.launch_id, "seed_playback_id": s.seed_playback_id,
        "seed_video_id": s.seed_video_id,
        "tuning": s.candidates.tuning, "recent_states": s.edits.recent_states,
        'candidate_context': {'choice_context': getattr(s.candidates, 'choice_context', {}),
            'group_allocation': getattr(s.candidates, 'group_allocation', {}),
            'now_posterior': getattr(s.candidates, 'now_posterior', {}),
            'now_sampled_at': getattr(s.candidates, 'now_sampled_at', 0),
            'now_gain': getattr(s.candidates, 'now_gain', 0.),
            'encoding_model': getattr(s.candidates, 'encoding_model', None)},
        "choices": s.choices, "rejected": sorted(s.rejected),
        "selected_occurrence_id": s.selected_occurrence_id,
        "stopped": s.stopped_by_user, "halted": s.halted, "error": s.error,
        "directions": {"active": directions.active, "slots": directions.slots,
            "revision": directions.revision, "menu_id": directions.menu_id,
            "feedback": directions.feedback, "skip_feedback_only": True,
            "energy_start": directions.energy_start,
            **({'filling': True} if directions.filling else {}),
            **({'continuation_excluded': sorted(directions.continuation_excluded)}
               if directions.continuation_excluded else {}),
            "decay": directions.decay} if directions else None}
    return json.dumps(state, sort_keys=True)


def restore(state: dict, candidates) -> Session:
    state = decode(state)
    if not state.get('app_owned'):
        raise ValueError('Native Radio checkpoint must be upgraded before restoration')
    s = Session(candidates, state["title"], phase=state["phase"])
    for key in ("local_id", "episode_id", "started_at", "tracks", "position",
                "heard", "transition", "choices"):
        if key in state:
            setattr(s, key, state[key])
    s.furthest = state.get("furthest", s.position)
    s.launch_id = state.get("launch_id")
    s.seed_playback_id = state.get('seed_playback_id')
    s.seed_video_id = state.get('seed_video_id')
    s.selected_occurrence_id = state.get('selected_occurrence_id')
    s.edits.recent_states = state.get("recent_states", [])
    s.rejected = set(state.get("rejected", []))
    s.error = state.get("error")
    # Restoring the application's playing slot never invents a fresh listen.
    s.observed_video = s.heard[-1]['key'] if s.heard else None
    s.directions = RadioDirections(candidates, s.tracks[0])
    saved_directions = state.get("directions")
    if saved_directions:
        for key in ("active", "slots", "revision", "menu_id"):
            setattr(s.directions, key, saved_directions[key])
        # Legacy negative strengths mixed skips and dislikes in the same value.
        s.directions.feedback = {key: strength for key, strength in saved_directions['feedback'].items()
                                 if strength >= 0 or saved_directions.get('skip_feedback_only')}
        s.directions.decay = {int(k): v for k, v in saved_directions.get("decay", {}).items()}
        s.directions.filling = saved_directions.get('filling', False)
        s.directions.energy_start = saved_directions.get('energy_start')
        s.directions.continuation_excluded = set(saved_directions.get('continuation_excluded', ()))
    metadata = list(s.tracks) + s.heard
    metadata += [t for branch in s.directions.slots if branch for t in branch["tracks"]]
    candidates.retain(metadata)
    s.directions.blocked.update(s.rejected)
    if s.stopped_by_user:
        s.stop.set()
    return s


class RadioPersistence:
    def __init__(self, checkpoints, *, paused=lambda: False, snapshot=encode):
        self.checkpoints = checkpoints
        self.paused = paused
        self.snapshot = snapshot
        self.transient = None
        self.last_saved = None
        self.lock = threading.RLock()
        _, self.revision = checkpoints.load()

    def launch_receipts(self):
        return self.checkpoints.launch_receipts()

    def reserve_launch(self, launch_id, episode):
        if launch_id is None:
            return True
        return self.checkpoints.reserve_launch(launch_id, episode)

    def load(self) -> dict | None:
        # Checkpoint reads must never wait for the database while holding this
        # lock: a stream publication already owns the writer before save takes
        # checkpoint ownership. Keep that order for readers as well.
        with self.lock:
            if self.transient is not None:
                return decode(json.loads(self.transient))
            previous = self.revision
        state, revision = self.checkpoints.load()
        with self.lock:
            if self.transient is not None:
                return decode(json.loads(self.transient))
            if self.revision == previous:
                self.revision = revision
            elif self.last_saved is not None:
                # A save completed during the read. Return that newer local
                # snapshot and keep its write token, rather than restoring the
                # older read over an intervening queue append or Stop.
                return decode(json.loads(self.last_saved))
            return decode(state) if state else None

    def view(self, reader) -> dict | None:
        """Project a committed page snapshot without changing our write token."""
        if self.transient is not None:
            return decode(json.loads(self.transient))
        state, _ = reader.radio_checkpoints.load()
        return decode(state) if state else None

    @finalizer
    def upgrade_native(self, store, *, now):
        """Import the old native checkpoint once into the ordinary queue.

        This reads saved data only. In-flight provider receipts are deliberately
        not replayed: committed playlist rows own order after cutover. Keep the
        original saved user playlist and the same episode/history/launch IDs.
        """
        if self.paused():
            return None
        with self.lock:
            with self.checkpoints.native_upgrade_transaction():
                state = self.load()
                if not state or state.get('app_owned'):
                    return state
                local_id = state.get('local_id')
                mirror = store.playlists.mirror_state(local_id) if local_id else None
                saved = store.playlists.device_playlist(local_id) if local_id else None
                tracks = state.get('tracks') or state.get('initial_tracks') or []
                if saved:
                    originals = {track.get('recording_id'): track for track in tracks}
                    tracks = [{**originals.get(row['recording_id'], {}), 'recording_id': row['recording_id'],
                               'key': row['identity_key'], 'video_id': row['primary_video_id'],
                               'title': row['title'], 'artist': row['artist']}
                              for row in saved['entries']]
                if not tracks:
                    raise ValueError('Saved Radio checkpoint has no ordinary tracks')
                if not mirror or mirror['scope_kind'] != 'app':
                    if saved:
                        entries = [tuple(row[key] for key in ('track_source_id', 'recording_id',
                            'recording_reference', 'playback_source_policy', 'source_pin_id'))
                            for row in saved['entries']]
                    else:
                        entries = []
                        for track in tracks:
                            source = self.checkpoints.resolve_track_source(
                                track.get('recording_id'), track.get('video_id'))
                            if source is None:
                                raise ValueError('Saved Radio recording no longer has a canonical source')
                            entries.append((source['id'], source['recording_id'], track.get('recording_reference'),
                                            track.get('playback_source_policy'), track.get('source_pin_id')))
                    # Preservation import uses the ordinary playlist API directly;
                    # current recommendation/version/duration rules cannot filter
                    # an already saved queue or collapse its repeated occurrences.
                    local_id = store.playlists.create_device_playlist(state['title'], entries,
                        generated=True, now=now)
                state.update(app_owned=True, identity=None, local_id=local_id, tracks=tracks,
                             phase=Phase.STOPPED if state.get('stopped') else Phase.PLAYING,
                             halted=False, error=None)
                for key in ('pending', 'pending_sent', 'pending_result', 'pending_started_at', 'pending_remove',
                            'replacement', 'requested_direction', 'song_handoff', 'initial_tracks', 'initial_handles'):
                    state.pop(key, None)
                choices = state.get('choices', {})
                state['choices'] = {next((track['key'] for track in tracks if track.get('video_id') == key), key): value
                                    for key, value in choices.items()}
                encoded = json.dumps(state, sort_keys=True)
                revision = self.checkpoints.upgrade_native(encoded, expected=self.revision)
            # Publish after commit, while still owning the save lock. Another
            # local save cannot race into the gap with the pre-upgrade token.
            # A failed import/repoint retains the old checkpoint and playlists.
            self.revision, self.last_saved, self.transient = revision, encoded, None
        return decode(state)

    def save_if_dirty(self, session: Session):
        """Avoid entering the SQLite writer on idle monitor ticks when unchanged."""
        encoded = self.snapshot(session)
        if encoded is None:
            return
        if encoded == self.last_saved and self.transient is None:
            return
        self.save(session)

    @finalizer
    def save(self, session: Session, *, store=None, now=None):
        # Enter the writer BEFORE taking checkpoint ownership. A reader holding
        # this lock while awaiting a SQL finalizer can deadlock a foreground
        # progress save on the writer. Capture and save together on that writer.
        with self.lock:
            # Capture after acquiring save ownership, so a waiting save
            # cannot publish a snapshot older than an intervening Stop or edit.
            # The snapshot callback releases its live-state lock before I/O.
            encoded = self.snapshot(session)
            if encoded is not None:
                self._write(encoded)

    @finalizer
    def stop_saved(self, launch_id: str | None = None, *, episode_id: str):
        """Cancel saved recovery without requiring a live native player."""
        with self.lock:
            state = self.load()
            if (not state or state.get('stopped')
                    or state.get('episode_id') != episode_id
                    or (launch_id is not None and state.get('launch_id') != launch_id)):
                return
            # Retain the saved queue and history; the ordinary compare-and-save
            # token prevents overwriting a concurrent replacement.
            logger.info('Radio stopped: reason=%s episode=%s local_playlist=%s playlist=%s position=%s phase=%s',
                        'cancel_saved_launch' if launch_id else 'stop_saved_request',
                        state.get('episode_id'), state.get('local_id'), state.get('playlist'),
                        state.get('position'), state.get('phase'))
            state.update(phase=Phase.STOPPED, stopped=True, halted=False)
            self._write(json.dumps(state, sort_keys=True))

    def _write(self, encoded):
        if encoded == self.last_saved and self.transient is None:
            return
        # Keep an unsaved app session in memory while writes are paused or its
        # ordinary playlist has not yet been assigned.
        if self.paused() or '"local_id": null' in encoded:
            state = json.loads(encoded)
            if self.paused() or ('local_id' in state and state['local_id'] is None):
                self.transient = encoded
                return
        if encoded != self.last_saved or self.transient is not None:
            self.revision = self.checkpoints.save(encoded, expected=self.revision)
        if encoded != self.last_saved:
            self.last_saved = encoded
        self.transient = None

