"""Select exact listening evidence using playback provenance and verified progress."""
from dataclasses import dataclass, field
from hashlib import sha256

from yt_playlist.core.history_policy import EXACT_TOLERANCE_S
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE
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
            self.paused = event.get('playback_state') == 'paused' or event.get('paused') == 1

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


def _on_air(row, radio):
    return row.get('on_air') or _queue(row) in radio


def generated_play(row, radio):
    return row.get('generated') and not _on_air(row, radio)


def verified_completions(store, rows, now, radio):
    """Return the confirmation time for each exact generated play that completed."""
    # Local playback persists completion on the exact capture. It is the same
    # evidence as verified native progress, without requiring a YouTube source.
    completed = {str(row['id']): row['local_completed_at'] for row in rows
                 if generated_play(row, radio) and row.get('local_completed_at') is not None
                 and row['local_completed_at'] <= now}
    live = [row for row in rows if row.get('live') and row.get('video_id')]
    generated = {row['id']: row['played_at'] for row in live if generated_play(row, radio)}
    if not generated:
        return completed
    events = store.player_events.completion_events(min(generated.values()) - EXACT_TOLERANCE_S, now)
    completed.update((str(key), at) for key, at in _completed_plays(live, events).items() if key in generated)
    return completed


def _origin(row):
    if row.get('album_start') or _queue(row).startswith('OLAK5uy_'):
        return 'album'
    if row.get('generated'):
        return 'generated'
    if row.get('membership_ref_id') is not None:
        return 'playlist'
    # A missing queue also occurs on automatic transitions.
    return 'unknown'


def admit_play(row, radio, quarantined, completed):
    """Use the reconciled event ID for one occurrence, independent of its upload and reports."""
    if _on_air(row, radio):
        return None
    local = row.get('local_entry_id') is not None
    play = {name: row.get(name) for name in (
        'id', 'account_id', 'identity_key', 'played_at', 'day', 'timezone', 'live',
        'playlist_ytm_id', 'membership_ref_id', 'audible_s', 'track_duration')}
    play.update(origin=_origin(row),
                playback_source='local' if local else 'youtube' if row.get('video_id') else 'unknown',
                known_at=row['played_at'] if local or row.get('live') else None)
    if row.get('generated'):
        proof = completed.get(str(row['id']))
        if proof is None:
            return None
        play.update(weight=GENERATED_COMPLETION_WEIGHT, completed_at=proof, known_at=proof)
    elif row['identity_key'] in quarantined:
        return None
    return play


def handoff(window, rows):
    """Pass each admitted occurrence on exactly once, retaining its original onset."""
    stages = {'now': [], 'today': [], 'recent': []}
    for row in rows:
        account, at = row['account_id'], row['played_at']
        session = window.active
        stage = 'now'
        if not (session and account == session.account and row['live'] and at >= session.started_at):
            stage = 'today'
            if at < window.day(account)[0]:
                stage = 'recent'
        stages[stage].append(row)
    return stages


def unpack(stages, since):
    rows = (row for stage in ('recent', 'today', 'now') for row in stages[stage] if row['played_at'] >= since)
    return sorted(rows, key=lambda row: (row['played_at'], row['id']))


def stage_inputs(radio, quarantined):
    return sha256(repr(('episodes-v1', sorted(radio), sorted(quarantined))).encode()).hexdigest()


def advance(store, current, since, now, radio, quarantined):
    """Initialize once, then accept the tail. A correction invalidates the affected snapshot."""
    cutoff = current.get('through')
    signature = stage_inputs(radio, quarantined)
    reusable = ('stages' in current and current['since'] <= since and cutoff <= now
                and current['eligibility'] == signature
                and list(store.history.taste_play_signature(cutoff)) == current['inputs'][1]
                and not (current.get('completion_after') is not None and
                         store.player_events.completion_evidence_added(current['completion_after'], cutoff, now)))
    prior = unpack(current['stages'], since) if reusable else []
    after = max(since, cutoff) if reusable else since
    incoming = [] if reusable and now == cutoff else store.history.listening_window_plays(after, now)
    if reusable:
        incoming = [row for row in incoming if row['played_at'] > cutoff]
    proof = verified_completions(store, incoming, now, radio)
    pending = ((reusable and current.get('completion_after') is not None)
               or any(generated_play(row, radio) for row in incoming))
    admitted = [play for row in incoming if (play := admit_play(row, radio, quarantined, proof)) is not None]
    return (prior + admitted, signature,
            store.player_events.latest_id() if pending else None)


def eligible_plays(store, since, now, *, quarantined=None, radio=None):
    """Share the worker's dated observations with live and prepared scoring."""
    def read():
        published = store.rec_proposals.get_proposals(PERMANENT_SURFACE) or {}
        current = published.get('current', {})
        excluded = set(radio_list_ids(store)) if radio is None else radio
        generated = store.rec_eligibility.generated_only_keys() if quarantined is None else quarantined
        return advance(store, current, since, now, excluded, generated)[0]
    return store.memoized_read(('staged-plays', since, now), read)
