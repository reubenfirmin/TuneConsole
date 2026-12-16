"""Versioned radio checkpoints. Restoring never performs a remote read or write."""
import json
import logging
import threading

from yt_playlist.core import radio_checkpoint, radio_journal
from yt_playlist.core.radio_checkpoint import encoder_digest
from yt_playlist.core.worker_coordinator import finalizer

from yt_playlist.rec.radio_directions import RadioDirections
from yt_playlist.web.radio_state import Phase, Session

logger = logging.getLogger(__name__)


def _durable_signature(encoded):
    """Compare checkpoints while ignoring volatile idle now_sampled_at ticks."""
    try:
        state = json.loads(encoded)
    except (TypeError, ValueError):
        return encoded
    context = state.get('candidate_context')
    if isinstance(context, dict) and 'now_sampled_at' in context:
        context = {**context, 'now_sampled_at': None}
        state = {**state, 'candidate_context': context}
        return json.dumps(state, sort_keys=True)
    return encoded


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
        "heard": s.heard, "transition": s.transition, "journal": s.journal,
        "launch_id": s.launch_id, "seed_playback_id": s.seed_playback_id,
        "seed_video_id": s.seed_video_id,
        "tuning": s.candidates.tuning, "recent_states": s.edits.recent_states,
        'candidate_context': {'choice_context': getattr(s.candidates, 'choice_context', {}),
            'group_allocation': getattr(s.candidates, 'group_allocation', {}),
            'now_posterior': getattr(s.candidates, 'now_posterior', {}),
            'now_sampled_at': getattr(s.candidates, 'now_sampled_at', 0),
            'now_gain': getattr(s.candidates, 'now_gain', 0.),
            'encoding_model': encoder_digest(getattr(s.candidates, 'encoding_model', None))},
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
                "heard", "transition", "choices", "journal"):
        if key in state:
            setattr(s, key, state[key])
    s.furthest = state.get("furthest", s.position)
    if 'journal' not in state:
        s.journal = radio_journal.historical(state)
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
        self.replaced = None
        self.lock = threading.RLock()
        state, self.revision = checkpoints.load()
        self.unjoined_playlist_id = (state.get('local_id') if state and state.get('app_owned')
                                     and state.get('phase') not in {Phase.STOPPING, Phase.STOPPED} else None)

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

    def save_if_dirty(self, session: Session):
        """Avoid entering the SQLite writer on idle monitor ticks when unchanged."""
        encoded = self.snapshot(session)
        if encoded is None:
            return False
        if self.transient is None and self.last_saved is not None and (
                encoded == self.last_saved
                or _durable_signature(encoded) == _durable_signature(self.last_saved)):
            return False
        self.save(session)
        return True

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
    def stop_saved(self, launch_id: str | None = None, *, episode_id: str,
                   reason: str | None = None, ending: dict | None = None, at: float | None = None,
                   track: dict | None = None):
        """Cancel saved recovery or record a final exit without requiring a live native player."""
        with self.lock:
            resolved_track = track
            if resolved_track is None and ending and at is not None and (occ := ending.get('occurrence')) is not None:
                lookup = getattr(self.checkpoints, 'occurrence_track', None)
                if lookup is not None:
                    resolved_track = lookup(episode_id, occ)
            if ending and at is not None and self.replaced and self.replaced[0] == episode_id:
                radio_journal.finish(self.replaced[1], at=at, **ending, track=resolved_track)
            state = self.load()
            if not state or state.get('episode_id') != episode_id:
                if ending and at is not None and not self.paused() and hasattr(self.checkpoints, 'finish'):
                    self.checkpoints.finish(episode_id, ending, at=at, track=resolved_track)
                return
            if launch_id is not None and state.get('launch_id') != launch_id:
                return
            if state.get('stopped'):
                if not ending or at is None:
                    return
                journal = state.get('journal') if isinstance(state.get('journal'), list) else radio_journal.historical(state)
                if not radio_journal.finish(journal, at=at, **ending, track=resolved_track):
                    return
                state['journal'] = journal
                self._write(json.dumps(state, sort_keys=True))
                return
            self.unjoined_playlist_id = None
            if ending and at is not None:
                journal = state.get('journal') if isinstance(state.get('journal'), list) else radio_journal.historical(state)
                radio_journal.finish(journal, at=at, **ending, track=resolved_track)
                state['journal'] = journal
            # Retain the saved queue and history; the ordinary compare-and-save
            # token prevents overwriting a concurrent replacement.
            logger.info('Radio stopped: reason=%s episode=%s local_playlist=%s playlist=%s position=%s phase=%s',
                        reason or ('cancel_saved_launch' if launch_id else 'stop_saved_request'),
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
            previous = self.replaced
            extra = {'replaced': previous} if previous else {}
            self.revision = self.checkpoints.save(encoded, expected=self.revision, **extra)
            if previous and self.revision[0] != previous[0] and self.replaced is previous:
                self.replaced = None
        if encoded != self.last_saved:
            self.last_saved = encoded
        self.transient = None

