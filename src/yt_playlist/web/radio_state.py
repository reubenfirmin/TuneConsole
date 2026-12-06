"""Radio lifecycle and session data, independent of transport and persistence."""
import logging
import threading
from dataclasses import dataclass, field
from enum import StrEnum
from uuid import uuid4

from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.rec.radio_directions import RadioDirections
from yt_playlist.rec.radio_policy import CandidateView, FeedbackContext, FeedbackUpdate, PlaybackHistory
from yt_playlist.web.radio_edits import RadioEdits

logger = logging.getLogger(__name__)


class Phase(StrEnum):
    PREPARING = "preparing"
    AWAITING_PLAYBACK = "awaiting_playback"
    PLAYING = "playing"
    APPENDING = "appending"
    REPLACING = "replacing"
    CONFLICT = "conflict"
    STOPPING = "stopping"
    STOPPED = "stopped"


_RUNNING = {Phase.AWAITING_PLAYBACK, Phase.PLAYING, Phase.APPENDING, Phase.REPLACING}
_TRANSITIONS = {
    Phase.PREPARING: {Phase.AWAITING_PLAYBACK, Phase.CONFLICT, Phase.STOPPING},
    **{phase: (_RUNNING - {phase}) | {Phase.CONFLICT, Phase.STOPPING} for phase in _RUNNING},
    Phase.CONFLICT: _RUNNING | {Phase.PREPARING, Phase.STOPPING},
    Phase.STOPPING: {Phase.STOPPED},
    Phase.STOPPED: set(),
}


@dataclass
class LaunchAdmission:
    launch_id: str | None
    requested_at: float | None = None
    cancelled: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    replay: bool = False
    trace: bool = False
    # HTTP recovery follows this application job, never extension output or
    # now-playing reports. Retain its outcome until launch lookup can serve it.
    result: dict | None = None
    error: str | None = None


@dataclass
class Session:
    client: object
    candidates: RadioCandidates
    identity: object
    title: str
    phase: Phase = Phase.PLAYING
    stop: threading.Event = field(default_factory=threading.Event)
    wake: threading.Event = field(default_factory=threading.Event)
    selected: list = field(default_factory=list)
    playlist: str | None = None
    local_id: int | None = None
    app_owned: bool = False
    tracks: list = field(default_factory=list)
    position: int = -1
    furthest: int = -1
    edits: RadioEdits = field(default_factory=RadioEdits)
    error: str | None = None
    selection_error: str | None = None
    exhausted: bool = False
    directions: RadioDirections | None = None
    directions_initial_requested: bool = False
    directions_pending: bool = False
    directions_worker_active: bool = False
    episode_id: str = field(default_factory=lambda: uuid4().hex)
    started_at: float = 0
    transition: int = 0
    # Canonical recording in the app's playing slot. Provider reports do not
    # set this value or advance the session.
    observed_video: str | None = None
    starts: dict = field(default_factory=dict)
    feedback_seen: set = field(default_factory=set)
    seen_menus: set = field(default_factory=set)
    choices: dict = field(default_factory=dict)
    # An explicit app choice can precede delivery of its playing-slot event.
    # Keep the exact saved occurrence through tuning; provider output never
    # confirms or clears this intent. The app's rotation consumes it.
    selected_occurrence_id: int | None = None
    heard: list = field(default_factory=list)
    rejected: set = field(default_factory=set)
    monitoring: bool = False
    feedback_dirty: bool = False
    # Last command published by this job; never extension completion evidence.
    queue_command: object | None = None
    playback_intent: int | None = None
    seed_playback_id: str | None = None
    # Exact source from explicit app Play, independent of card observations.
    seed_video_id: str | None = None
    launch_id: str | None = None
    metadata_checked_at: float = 0
    metadata_revision: int = 0
    metadata_rejected: set = field(default_factory=set)
    candidates_checked_at: float = 0
    feedback_checked_at: float = 0
    preparation_requested: bool = False
    now_refreshing: bool = False
    now_requested_at: float | None = None

    def candidate_view(self):
        return CandidateView(self.candidates, self.directions, tuple(self.selected),
                             frozenset(self.rejected), frozenset(self.metadata_rejected), self.local_id,
                             self.history_view().current)

    def history_view(self):
        return PlaybackHistory(tuple(self.tracks), tuple(self.heard), self.position, self.furthest, self.transition)

    def feedback_context(self):
        # Starts belong to app recording slots. Listening evidence identifies
        # its actual audio source; map those identities without observing the
        # player or letting a report rotate this session. The reader supplies
        # the ordinary playlist's account and mirror solely for attribution.
        starts = {track['video_id']: self.starts[track['key']]
                  for track in (*self.tracks, *self.heard)
                  if track.get('video_id') and track['key'] in self.starts}
        current = self.history_view().current
        return FeedbackContext(None, None, self.started_at, starts,
                               current.get('video_id') if current else None, (),
                               frozenset(self.feedback_seen))

    def accept_feedback(self, update: FeedbackUpdate):
        self.directions.blocked = set(update.blocked)
        self.directions.feedback = update.strengths
        self.feedback_seen = set(update.seen)
        self.feedback_dirty = self.feedback_dirty or update.changed

    def accept_tracks(self, tracks, now):
        """Apply a confirmed queue under the caller's state lock, preserving heard positions."""
        if [t['video_id'] for t in tracks] == [t['video_id'] for t in self.tracks]:
            if list(tracks) != self.tracks:
                self.tracks = list(tracks)
                by_video = {t['video_id']: t for t in tracks}
                self.selected = [by_video.get(t['video_id'], t) for t in self.selected]
                self.metadata_revision += 1
            return
        self.edits.recent_states = [state for state in self.edits.recent_states if now - state['at'] < 60]
        self.edits.recent_states.append({'ids': [t['video_id'] for t in self.tracks], 'at': now})
        current = self.tracks[self.position]['video_id'] if self.position >= 0 else None
        past = {t['video_id'] for t in self.tracks[:self.furthest + 1]}
        self.position = next((i for i, t in enumerate(tracks) if t['video_id'] == current), -1)
        self.furthest = max((i for i, t in enumerate(tracks) if t['video_id'] in past), default=-1)
        self.tracks = list(tracks)
        self.selected = list(tracks)

    @property
    def starting(self):
        return self.phase == Phase.PREPARING

    @property
    def halted(self):
        return self.phase == Phase.CONFLICT

    @property
    def stopped_by_user(self):
        return self.phase in {Phase.STOPPING, Phase.STOPPED}

    def move(self, phase: Phase):
        if phase == self.phase:
            return
        if phase not in _TRANSITIONS[self.phase]:
            raise ValueError(f"Illegal radio transition: {self.phase} to {phase}")
        self.phase = phase

    def running_phase(self):
        """Application queue state has no provider-completion phase."""
        return Phase.PLAYING

    def settle(self):
        if not self.halted and not self.stopped_by_user:
            self.move(self.running_phase())

    def request_stop(self, *, reason='requested'):
        if not self.stopped_by_user:
            logger.info('Radio stopped: reason=%s episode=%s local_playlist=%s playlist=%s position=%d phase=%s',
                        reason, self.episode_id, self.local_id, self.playlist, self.position, self.phase)
            self.move(Phase.STOPPING)
        self.stop.set()
        self.wake.set()


def selected_slot(s: Session):
    return s.directions.active if s.directions else None
