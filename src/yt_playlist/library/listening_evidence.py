"""Select exact listening evidence using playback provenance and verified progress."""
from dataclasses import dataclass, field
import json

from yt_playlist.core.history_policy import EXACT_TOLERANCE_S
from yt_playlist.library.listen_derive import COMPLETION_RATIO, classify_exit


GENERATED_COMPLETION_WEIGHT = 0.5


def _queue(row):
    return (row.get('playlist_ytm_id') or '').removeprefix('RDAMPL')


def _playback(row):
    return row['account_id'], row['video_id'], _queue(row)


@dataclass
class _PlaybackProgress:
    play: dict
    at: float
    origin: float | None = None
    position: float = 0.
    spans: list[tuple[float, float]] = field(default_factory=list)
    paused: bool = False

    def observe(self, event):
        position, at = event['position'], event['at']
        if self.origin is None and event['kind'] == 'tick' and at - self.play['played_at'] <= EXACT_TOLERANCE_S:
            self.origin = position
        elif not self.paused:
            # A seek can advance the media clock instantly. Only credit progress that fits here.
            end = min(position, self.position + (at - self.at))
            if end > self.position:
                self.spans.append((self.position, end))
        self.at, self.position = at, position
        if event['kind'] == 'state':
            try:
                state = json.loads(event['payload'] or '{}')
            except (TypeError, ValueError):
                state = {}
            if isinstance(state, dict):
                self.paused = state.get('state') == 'paused' or state.get('paused') is True

    def reached_end(self, duration):
        duration = self.play['track_duration'] or duration
        origin = self.origin or 0.
        if classify_exit(self.position - origin, duration) != 'completion':
            return False
        # A rewind can cover the same position again. Merge those overlaps
        # before counting how much of the recording played.
        covered_until, listened = origin, 0.
        for start, end in sorted(self.spans):
            end = min(end, origin + duration)
            if end > covered_until:
                listened += max(0., end - max(start, covered_until))
                covered_until = end
        return listened >= COMPLETION_RATIO * duration


def _completed_plays(live, events):
    """Match an exit and measurable progress to the same account, YouTube source and queue."""
    starts = iter(live)
    next_start = next(starts, None)
    ticks, active, completed = {}, {}, {}
    for event in events:
        key = _playback(event)
        while next_start is not None and next_start['played_at'] <= event['at']:
            signature, at = _playback(next_start), next_start['played_at']
            tick = ticks.get(signature)
            progress = _PlaybackProgress(next_start, at)
            if tick is not None and at - tick['at'] <= EXACT_TOLERANCE_S:
                progress.origin = progress.position = tick['position']
            active[signature] = progress
            next_start = next(starts, None)
        if event['kind'] == 'tick':
            ticks[key] = event
        progress = active.get(key)
        if progress is None:
            continue
        progress.observe(event)
        kind = event['kind']
        if kind not in {'ended', 'track_exit', 'bye'}:
            continue
        complete = progress.reached_end(event['duration'])
        if complete:
            completed[progress.play['id']] = event['at']
        if complete or kind == 'track_exit':
            del active[key]
    return completed


def radio_list_ids(store):
    """Find generated radio queues, including old ones with retained provenance."""
    saved = store.playlists.radio_playlist_ids()
    active = sorted(store.transient_radio_playlists.copy())
    return list(dict.fromkeys(playlist for playlist in saved + active if playlist))


def generated_play(row, radio):
    return row.get('generated') or _queue(row) in radio


def verified_completions(store, rows, now, radio):
    """Return the confirmation time for each exact generated play that completed."""
    # Local playback persists completion on the exact capture. It is the same
    # evidence as verified native progress, without requiring a YouTube source.
    completed = {row['id']: row['local_completed_at'] for row in rows
                 if generated_play(row, radio) and row.get('local_completed_at') is not None
                 and row['local_completed_at'] <= now}
    live = [row for row in rows if row.get('live') and row.get('video_id')]
    generated = {row['id']: row['played_at'] for row in live if generated_play(row, radio)}
    if not generated:
        return completed
    events = store.player_events.completion_events(min(generated.values()) - EXACT_TOLERANCE_S, now)
    completed.update((key, at) for key, at in _completed_plays(live, events).items() if key in generated)
    return completed


def eligible_plays(store, since, now, *, quarantined=None, radio=None):
    """Keep deliberate plays and admit generated plays once progress confirms completion."""
    if quarantined is None:
        quarantined = store.rec_eligibility.generated_only_keys()
    if radio is None:
        radio = set(radio_list_ids(store))
    rows = store.history.listening_window_plays(since, now)
    completed = verified_completions(store, rows, now, radio)
    eligible = []
    for row in rows:
        if generated_play(row, radio):
            if row['id'] in completed:
                eligible.append({**row, 'weight': GENERATED_COMPLETION_WEIGHT, 'completed_at': completed[row['id']]})
        elif row['identity_key'] not in quarantined:
            eligible.append(row)
    return eligible
