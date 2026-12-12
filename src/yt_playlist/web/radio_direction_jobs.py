"""Independent On Air continuation and alternative preparation.

The existing session events request work here. Calculations use coordinator
readers; each completed stream gets its own short writer publication. There is
no timer searching for short streams, private executor or durable job state.
"""
import logging
import time
from dataclasses import dataclass, field

from yt_playlist.core.activity import WorkClosing
from yt_playlist.core.worker_coordinator import Again, BACKGROUND, finalize
from yt_playlist.rec.radio_directions import draw_roles

logger = logging.getLogger(__name__)
REFILL = 'radio_preview_refill'
REPLACEMENT = 'radio_stream_replacement'


@dataclass
class _Lane:
    session: object
    kind: str
    queued: dict = field(default_factory=dict)
    requested: dict = field(default_factory=dict)
    retries: dict = field(default_factory=dict)
    draws: dict = field(default_factory=dict)
    running: int | None = None
    running_force: bool = False
    deferred: bool = False


class RadioDirectionJobs:
    def __init__(self, work, listening, current, published, *, notify=None):
        self.work, self.listening = work, listening
        self.current, self.published = current, published
        self.notify = notify
        self.lock = listening.lock
        self._lanes = {}

    @staticmethod
    def _name(s, kind):
        return f'{kind}-{id(s)}'

    def _current(self, s):
        return self.work.accepting and not s.stop.is_set() and self.current(s)

    def _sync_pending_locked(self, s):
        pending = {queued: ('refill' if other.kind == REFILL and s.directions.slots[queued]
                            else 'replacement')
                   for other in self._lanes.values() if other.session is s
                   for queued in (*other.queued, *((other.running,) if other.running is not None else ()))}
        if s.directions:
            # Pending artwork describes admitted work, not a snapshot of
            # the menu that a completed reader may have replaced.
            s.directions.pending = pending
        s.directions_pending = bool(pending)
        s.directions_worker_active = s.directions_pending
        return pending

    def _schedule_lane(self, s, name):
        try:
            # Background stream calculations use BACKGROUND parallel so they
            # never wait behind serial maintenance AND never occupy the single
            # foreground INTERACTIVE slot reserved for user DB actions.
            self.work.schedule(name, lambda name=name: self._turn(name),
                               priority=BACKGROUND, parallel=True)
        except WorkClosing:
            self.cancel(s)
        except RuntimeError:
            if self.work.accepting:
                raise
            self.cancel(s)

    def request(self, s, *, force=False, slots=None, defer_replacements=False):
        """Coalesce an ordinary event, without cancelling useful calculations.

        Alternative replacements are sequential with each other. They use a
        different worker type and reader slot from the active refill, so either
        can publish while the other is still calculating. On initial launch,
        ``defer_replacements=True`` keeps alternative slots pending until the
        active stream publishes and the 2-track fill schedules YouTube publish.
        """
        schedule = []
        with self.lock:
            if not self._current(s) or s.directions is None:
                return
            requested = self.listening.direction_requests(s, force=force) if slots is None else slots
            # The replacement reader visits these slots sequentially. Share
            # only this request's roles and first guided groups, never ranking
            # state. Coalescing and transient retries keep the original draw.
            alternatives = []
            for slot in dict.fromkeys(requested):
                kind = REFILL if slot == s.directions.active else REPLACEMENT
                name = self._name(s, kind)
                lane = self._lanes.get(name)
                if lane is None:
                    deferred = bool(defer_replacements and kind == REPLACEMENT)
                    lane = self._lanes[name] = _Lane(s, kind, deferred=deferred)
                    if not deferred:
                        schedule.append((name, kind))
                elif lane.deferred and not defer_replacements:
                    lane.deferred = False
                    schedule.append((name, kind))
                if kind == REPLACEMENT and (slot not in lane.draws or force):
                    alternatives.append(slot)
                lane.queued[slot] = force or lane.queued.get(slot, False)
                lane.requested.setdefault(slot, time.monotonic())
                s.directions.pending[slot] = ('refill' if kind == REFILL and s.directions.slots[slot]
                                              else 'replacement')
            if alternatives:
                entries = set()
                replacements = self._lanes[self._name(s, REPLACEMENT)]
                for slot, role in draw_roles(alternatives).items():
                    replacements.draws[slot] = (role, entries)
            s.directions_pending = bool(s.directions.pending)
            s.directions_worker_active = s.directions_pending
        for name, _kind in schedule:
            self._schedule_lane(s, name)

    def active_replacing(self, s):
        """True while a forced rebuild of the active stream is queued or running."""
        with self.lock:
            lane = self._lanes.get(self._name(s, REFILL))
            if lane is None or lane.session is not s or s.directions is None:
                return False
            active = s.directions.active
            return bool(lane.queued.get(active) or (lane.running == active and lane.running_force))

    def release_replacements(self, s):
        """Schedule deferred alternative stream slots after initial queue fill."""
        name = self._name(s, REPLACEMENT)
        with self.lock:
            lane = self._lanes.get(name)
            if lane is None or not lane.deferred or not self._current(s):
                return
            lane.deferred = False
            if not lane.queued:
                self._lanes.pop(name, None)
                self._sync_pending_locked(s)
                return
        self._schedule_lane(s, name)

    def cancel(self, s):
        """Stop queued work and clear transient busy state; admitted reads unwind."""
        with self.lock:
            for kind in (REFILL, REPLACEMENT):
                name = self._name(s, kind)
                self._lanes.pop(name, None)
                self.work.coordinator.cancel(name)
            if s.directions:
                s.directions.pending.clear()
                s.directions.filling = False
            s.directions_pending = s.directions_worker_active = False

    def _turn(self, name):
        cleared_pending = False
        with self.lock:
            lane = self._lanes.get(name)
            if lane is None:
                return
            s = lane.session
            if not self._current(s):
                self.cancel(s)
                return
            if not lane.queued:
                had_pending = bool(s.directions_pending)
                self._lanes.pop(name, None)
                pending = self._sync_pending_locked(s)
                cleared_pending = had_pending and not pending
            else:
                slot = next(iter(lane.queued))
                force = lane.queued.pop(slot)
                draw = lane.draws.pop(slot, None)
                requested_at = lane.requested.pop(slot)
                lane.running = slot
                lane.running_force = bool(force)
                started_at = time.monotonic()
        if cleared_pending:
            if self.notify is not None:
                self.notify()
            return
        if lane.running is None:
            return
        result = None
        with self.work.worker_run('radio_preview_refill' if lane.kind == REFILL
                                  else 'radio_stream_replacement') as execution:
            try:
                result = self.listening.prepare_direction(s, slot, force=force, draw=draw,
                    cancelled=lambda: not self._current(s) or self._lanes.get(name) is not lane)
            except WorkClosing:
                pass
            except Exception:
                # Keep the previous preview during bounded retries. A later
                # ordinary event can try again after those retries are spent.
                logger.warning('On Air stream preparation deferred: slot=%s kind=%s',
                               slot, lane.kind, exc_info=True)
            finished = finalize(self._finish, name, lane, slot, result, force, draw)
            if execution is not None:
                execution.status = 'completed' if result is not None else 'deferred'
                execution.result = (f'episode={s.episode_id} slot={slot} transition={s.transition} '
                    f'queue_wait={started_at - requested_at:.3f}s '
                    f'prepare_publish={time.monotonic() - started_at:.3f}s')
            return finished

    def _finish(self, name, lane, slot, result, force=False, draw=None):
        with self.lock:
            s = lane.session
            if self._lanes.get(name) is not lane:
                return
            if not self._current(s):
                self.cancel(s)
                return
            had_pending = bool(s.directions_pending)
            published = self.listening.publish_direction(s, result) if result is not None else ()
            changed = bool(published) and published[0] is not None
            lane.running = None
            lane.running_force = False
            delay = 0
            if result is None:
                attempts = lane.retries.get(slot, 0) + 1
                lane.retries[slot] = attempts
                if attempts < 3:
                    # Retry a transient read without holding a reader or the
                    # writer during backoff. Later alternatives go first.
                    delay = .5 * 2 ** (attempts - 1) if not lane.queued else 0
                    if draw is not None and not lane.queued.get(slot):
                        lane.draws[slot] = draw
                    lane.queued[slot] = force or lane.queued.get(slot, False)
                    lane.requested.setdefault(slot, time.monotonic())
            else:
                lane.retries.pop(slot, None)
                # The first slot is the arriving publication; the remainder
                # are precise head removals, including its own slot if needed.
                repairs = list(published[1:])
                if changed and self.listening.direction_lost_songs(s, result):
                    # Publish the useful remainder first, then replace the
                    # specific songs made ineligible during this calculation.
                    repairs.append(slot)
                if repairs:
                    self.request(s, slots=repairs)
            more = bool(lane.queued)
            if not more:
                self._lanes.pop(name)
            exhausted_active = bool(lane.kind == REFILL and not changed and not more)
            pending = self._sync_pending_locked(s)
            cleared_pending = had_pending and not pending
            was_filling = bool(s.directions and s.directions.filling)
            if s.directions and not pending:
                s.directions.filling = False
                s.feedback_dirty = False
            finished_filling = was_filling and bool(
                s.directions and not s.directions.filling and any(s.directions.slots))
        if exhausted_active:
            self.release_replacements(s)
        if changed or finished_filling:
            # The controller checkpoints and schedules queue work here; provider
            # acquisition and ranking must stay out of this writer callback.
            # Never strand remaining queued slots in this lane if checkpoint
            # persistence fails transiently.
            try:
                self.published(s, slot)
            except WorkClosing:
                raise
            except Exception:
                logger.warning('On Air stream publication callback deferred: slot=%s kind=%s',
                               slot, lane.kind, exc_info=True)
        elif cleared_pending and self.notify is not None:
            self.notify()
        return Again(delay) if more else None
