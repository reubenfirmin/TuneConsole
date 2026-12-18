"""Playback continuity, local listening days and confidence-gated fast taste readings."""
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

import numpy as np

from yt_playlist.core.listening_calendar import zone
from yt_playlist.core.rec_model_policy import SESSION_IDLE_S
from yt_playlist.rec.transient_math import decay_weight


@dataclass(frozen=True)
class PlaybackSession:
    account: int | None
    started_at: float
    last_at: float

    @property
    def expires_at(self):
        return self.last_at + SESSION_IDLE_S

    @property
    def episode(self):
        return f'{self.account}:{self.started_at}'


def playback_order(row):
    return row['at'], row.get('kind') == 'bye'


def first_session(activity, deadline):
    """Find the first session started before pre-play steering would expire."""
    sessions = {}
    for row in sorted(activity, key=playback_order):
        if row['at'] >= deadline:
            break
        if (session := advance_session(sessions, row)) is not None:
            return session
    return None


def playback_sessions(activity, now):
    """Reconstruct the audible sessions still active at the supplied time."""
    sessions = {}
    for row in sorted(activity, key=playback_order):
        if row['at'] > now:
            break
        advance_session(sessions, row)
    return [session for session in sessions.values() if now < session.expires_at]


def active_session(activity, now):
    return max(playback_sessions(activity, now), key=lambda session: session.last_at, default=None)


def advance_session(sessions, row):
    account, at, kind = row.get('account_id'), row['at'], row.get('kind')
    if kind is not None:
        if kind == 'bye':
            if not row.get('continuation'):
                sessions.pop(account, None)
            return None
        if (row.get('paused') or row.get('muted')
                or row.get('tab_muted') or row.get('volume') == 0
                or (kind == 'state' and row.get('playback_state') != 'playing')):
            return None
    previous = sessions.get(account)
    started = previous.started_at if previous and at < previous.expires_at else at
    sessions[account] = PlaybackSession(account, started, at)
    return sessions[account]


def calendar_window(now, timezone):
    local = datetime.fromtimestamp(now, zone(timezone))
    start = datetime.combine(local.date(), time.min, local.tzinfo).timestamp()
    end = datetime.combine(local.date() + timedelta(days=1), time.min, local.tzinfo).timestamp()
    return start, end


@dataclass(frozen=True)
class ListeningWindow:
    now: float
    active: PlaybackSession | None
    days: dict
    window_h: float = float('inf')

    def day(self, account=None):
        return self.days.get(account, self.days[None])

    def stage(self, at, account, *, live=True, day_start=None, session_at=None):
        """The same exclusive handoff for a play, a choice or a replayed observation."""
        session_at = at if session_at is None else session_at
        if at > self.now or session_at > self.now:
            return None
        if (live and self.active and (account is None or account == self.active.account)
                and session_at >= self.active.started_at and at > self.now - self.window_h * 3600):
            return 'now'
        start = self.day(account)[0] if day_start is None else day_start
        return 'today' if at >= start else 'recent'

    def refresh_at(self, current):
        return min(self.expires_at, min(current, default=float('inf')) + self.window_h * 3600)

    def temporary_evidence(self, at, account, horizon_days, *, session_at=None):
        """One clock and one exclusive layer for appetite and repeat pressure."""
        end = at + horizon_days * 86400
        layer = self.stage(at, account, session_at=session_at)
        if layer is None or self.now >= end:
            return None
        boundary = end
        if layer == 'now':
            boundary = min(end, self.active.expires_at, at + self.window_h * 3600)
        elif layer == 'today':
            boundary = min(end, self.day(account)[1])
        return dict(layer=layer, layer_until=boundary, expires_at=end)

    @property
    def expires_at(self):
        return min(*(end for _, end in self.days.values()),
                   self.active.expires_at if self.active else float('inf'))

    def read(self, plays, *, observed=False):
        stages = {'now': [], 'today': []}
        for row in plays:
            at, account = row['played_at'], row.get('account_id')
            stage = self.stage(at, account, live=row.get('live', True))
            if stage in stages:
                stages[stage].append(row)
            if observed and stage == 'now' and at >= self.day(account)[0]:
                stages['today'].append(row)
        return LayerPlays.from_stages(stages)


def _summarize(rows):
    plays, weights = {}, {}
    for row in rows:
        _retain_play(plays, weights, row["identity_key"], row["played_at"], row.get("weight", 1.))
    return plays, weights


def _retain_play(plays, weights, key, at, weight):
    previous = plays.get(key, -float('inf'))
    if at > previous or (at == previous and weight > weights.get(key, 1.)):
        plays[key] = at
        if weight < 1.:
            weights[key] = weight
        else:
            weights.pop(key, None)


@dataclass(frozen=True)
class LayerPlays:
    current: dict
    today: dict
    current_weights: dict = field(default_factory=dict)
    today_weights: dict = field(default_factory=dict)
    current_count: int | None = None
    today_count: int | None = None

    @classmethod
    def from_stages(cls, stages):
        current, current_weights = _summarize(stages["now"])
        today, today_weights = _summarize(stages["today"])
        return cls(current, today, current_weights, today_weights, len(stages["now"]), len(stages["today"]))


@dataclass
class RecentEvidence:
    latest: dict
    modes: list
    vectors: object
    index: dict
    layers: LayerPlays | None = None

    def since(self, timestamp):
        return {key: ts for key, ts in self.latest.items() if ts >= timestamp}


def _classified_mode_plays(evidence, latest, min_events):
    """Nearest active mode for each usable key, or None below the gate."""
    modes, CV, cidx = evidence.modes, evidence.vectors, evidence.index
    if not modes or CV is None:
        return None
    played_keys = [key for key in latest if key in cidx]
    if len(played_keys) < min_events:
        return None

    mode_ids = [mode["mode_id"] for mode in modes]
    C = np.stack([mode["centroid"].astype(np.float64) for mode in modes])
    if C.shape[1] != CV.shape[1]:
        # Content preparation can change dimensions before the modes are rebuilt.
        # Read that stale-centroid window as quiet rather than crashing Home.
        return None
    return [(mode_ids[int((C @ CV[cidx[key]].astype(np.float64)).argmax())], key)
            for key in played_keys]


def now_mode_mix(evidence, now, *, window_h, min_events):
    """Shared internals for `now_mode_posterior` and the taste_viz NOW ribbon: the {mode_id: share}
    posterior, `n` (the count of distinct played keys that fed it), and the active mode list used to
    build it (so a caller wanting mode labels doesn't have to re-fetch them).
    Returns (None, 0, modes) below the confidence gate - `modes` may still be non-empty even when the
    gate isn't cleared. Public (not `_`-prefixed): taste_viz needs the full mix, not just the reduced
    readings the other two callers take from it.
    """
    modes = evidence.modes
    latest = evidence.layers.current if evidence.layers else evidence.since(now - window_h * 3600.0)
    classified = _classified_mode_plays(evidence, latest, min_events)
    if classified is None:
        return None, 0, modes

    evidence_weights = evidence.layers.current_weights if evidence.layers else {}
    counts = {}
    for mid, key in classified:
        counts[mid] = counts.get(mid, 0.) + evidence_weights.get(key, 1.)
    total = len(classified)
    return {mid: c / total for mid, c in counts.items()}, total, modes


def now_mode_posterior(evidence, now, *, window_h, min_events) -> dict | None:
    """{mode_id: share} over the user's active taste modes, read from the last `now_window_h` hours of
    captured real plays, or None below the confidence gate.

    Plays are deduped per identity_key (each key's latest timestamp in the window wins, though the
    timestamp itself doesn't otherwise matter here: this layer classifies WHAT was played, not WHEN).
    Each distinct played key with a content vector is assigned to its nearest active-mode centroid by
    cosine (content vectors and mode centroids are both L2-unit, so cosine == dot; same nearest-
    centroid rule). Each mode receives a fraction of the original
    play count, with reduced mass for completed generated plays.

    Returns None when: there are no active taste modes; no content vector model has been built; or
    fewer than `now_min_events` distinct played keys in the window have a content vector. Plays are
    read from play_events ONLY (real timestamps), never coarse listening observations: a
    noon-bucket history row happening to fall inside the window carries no real-time information and
    must not count toward "right now".
    """
    posterior, _n, _modes = now_mode_mix(evidence, now, window_h=window_h, min_events=min_events)
    return posterior


def evidence_coverage(evidence, now, *, window_h) -> dict:
    """Coverage/confidence facts for the UI, computed from the exact NOW/Session play source.

    `total` is distinct eligible real-time plays; `mapped` is the
    subset with a content vector and therefore able to vote in the mode posterior.
    """
    cidx = evidence.index

    def one(latest):
        mapped = sum(k in cidx for k in latest)
        total = len(latest)
        return {"total": total, "mapped": mapped,
                "coverage": mapped / total if total else None}

    captured = evidence.layers or LayerPlays(evidence.since(now - window_h * 3600),
                                              evidence.since(now - 24 * 3600))
    return {"now": one(captured.current), "session": one(captured.today)}


def session_mode_mix(evidence, now, *, min_events, halflife_h):
    """Read the decayed distribution of earlier listening today for display."""
    modes = evidence.modes
    latest = evidence.layers.today if evidence.layers else evidence.since(now - 24 * 3600.0)
    classified = _classified_mode_plays(evidence, latest, min_events)
    if classified is None:
        return None, 0, modes

    evidence_weights = evidence.layers.today_weights if evidence.layers else {}
    weights = {}
    total = 0.
    for mid, key in classified:
        decay = decay_weight(now - latest[key], halflife_h / 24.0)
        weights[mid] = weights.get(mid, 0.) + decay * evidence_weights.get(key, 1.)
        total += decay
    n = len(classified)
    if total <= 0:
        return None, n, modes
    return {mid: w / total for mid, w in weights.items()}, n, modes
