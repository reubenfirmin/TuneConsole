"""Independent stream planning and attribution for application-owned On Air.

Player output is presentation and listening evidence, never a planning trigger.
The application queue owns continuation; each reader prepares one stream and
publishes it briefly under the session lock.
"""
from copy import deepcopy
from dataclasses import dataclass
from uuid import uuid4

from yt_playlist.core import radio_journal
from yt_playlist.core.activity import check_stopping, cancellable_work
from yt_playlist.core.rec_model_policy import SESSION_IDLE_S
from yt_playlist.rec import choice_evidence, measurement, musical_character, radio_rotation, radio_tuning
from yt_playlist.rec.radio_restored import RestoredCandidates
from yt_playlist.rec.radio_directions import DEPTH
from yt_playlist.rec.radio_identity import excluded as track_excluded
from yt_playlist.web.radio_state import selected_slot


@dataclass(frozen=True)
class DirectionResult:
    """One completed stream, with concrete membership checked at publication."""
    source: object
    slot: int
    choice_id: str | None
    active: bool
    planned: object


def _track_group_evidence(context, group_key):
    group = next((group for group in context.get('musical_groups', ())
                  if group.get('group_id') == group_key), None)
    if group:
        return {'group_id': group_key}
    return {'mode_id': group_key} if group_key and group_key != 'local' else {}


def _evidence_track(track):
    return {key: track[key] for key in ('key', 'video_id', 'recording_id', 'genre') if track.get(key) is not None}


class RadioListening:
    def __init__(self, store, policy, lock, now_fn):
        self.store, self.policy = store, policy
        self.lock, self.now_fn = lock, now_fn

    def record_seed_choice(self, menu_id, option_id, episode_id, published_at, *, requested_at=None):
        details = {'episode_id': episode_id}
        if requested_at is not None:
            details['launch_requested_at'] = requested_at
        choice_evidence.safe_respond(self.store, menu_id, 'choice', published_at,
            option_id=option_id, details=details)

    def _set_offer_context(self, planned, s, history):
        planned.offer_time = self.now_fn()
        planned.session_started_at = s.started_at
        cutoff = planned.offer_time - SESSION_IDLE_S
        planned.observed_plays = len({track['key'] for track in history.heard
            if s.starts.get(track['key'], 0.) > cutoff})

    @staticmethod
    def _direction_history(source, history):
        position = max(0, history.furthest)
        source.retired = {track['key'] for track in (*history.tracks[:position + 1], *history.heard)}
        source.version_occupied = {track['key'] for track in (*history.tracks, *history.heard)
                                   if track['key'] in source.retired}
        return list(history.heard or history.tracks[:1]), list(history.tracks[position + 1:])

    def direction_requests(self, s, *, force=False):
        """Route the existing session event without performing catalog work."""
        with self.lock:
            source = s.directions
            if s.stop.is_set() or source is None:
                return []
            history = s.history_view()
            heard, _ = self._direction_history(source, history)
            return source.work_slots(heard, history.transition, force=force)

    def prepare_direction(self, s, slot, *, force=False, cancelled, draw=None):
        """Calculate one detached stream; Stop and playback keep the session lock."""
        with self.lock:
            source = s.directions
            if source is None or s.stop.is_set() or cancelled():
                return None
            branch = source.slots[slot]
            planned = source.snapshot()
            history = s.history_view()
            heard, scheduled = self._direction_history(planned, history)
            self._set_offer_context(planned, s, history)
            result = DirectionResult(source, slot, branch['id'] if branch else None,
                                     slot == source.active, planned)
        with cancellable_work(cancelled):
            if isinstance(planned.candidates, RestoredCandidates):
                planned.candidates = planned.candidates.planning_model()
            # Candidate paging/ranking caches are mutable. Reuse the established
            # tuning snapshot instead of sharing those caches between readers.
            fork = getattr(planned.candidates, 'for_tuning', None)
            private = fork(planned.candidates.tuning) if callable(fork) else None
            if private is not None:
                private.rng.seed(planned.candidates.rng.getrandbits(128))
                if hasattr(private, '_credit_cache'):
                    private._credit_cache = dict(private._credit_cache)
                planned.candidates = private
            planned.update_slot(slot, deepcopy(heard), deepcopy(scheduled), history.transition,
                                force=force, draw=draw)
        return result

    def publish_direction(self, s, result):
        """Merge useful completed work on the writer, even after playback advances.

        A newer listen or feedback is input to the next pass, not a reason to
        throw away six calculated songs. The concrete offer must still occupy
        this slot and retain its active/alternative role. Remove recordings now
        heard or blocked, and keep the saved playback prefix authoritative.
        Return the published slot followed by the concrete head-repair slots,
        which can include this slot or another conflicting alternative.
        """
        with self.lock:
            source, slot = s.directions, result.slot
            if source is not result.source or s.stop.is_set():
                return ()
            old = source.slots[slot]
            if ((old['id'] if old else None) != result.choice_id
                    or (slot == source.active) != result.active):
                return ()
            branch = deepcopy(result.planned.slots[slot])
            if branch is None:
                return ()
            history = s.history_view()
            _, scheduled = self._direction_history(source, history)
            excluded = source.retired | source.blocked
            if result.active:
                excluded |= source.continuation_excluded
            # Queue growth can have committed a new successor while this reader
            # ran. Never replace that saved prefix with the reader's older one,
            # and never deduplicate deliberate repeated occurrences within it.
            # Already-committed future occurrences keep deliberate repeats of
            # earlier heard songs; only blocked/disallowed tracks are removed.
            prefix = list(scheduled) if result.active else []
            tracks = [track for track in prefix
                      if not track_excluded(track, source.blocked) and source._allowed(track)]
            seen = {track['key'] for track in tracks}
            current_key = history.current['key'] if history.current else None
            for track in branch['tracks']:
                if track['key'] in seen:
                    continue
                if track.get('_radio_replay'):
                    blocked = source.blocked | ({current_key} if current_key is not None else set())
                else:
                    blocked = excluded
                if track_excluded(track, blocked) or not source._allowed(track):
                    continue
                tracks.append(track)
                seen.add(track['key'])
            branch['tracks'] = tracks[:DEPTH]
            if not result.active and not branch['tracks']:
                planned = result.planned
                previously_excluded = planned.retired | planned.blocked
                lost_after_planning = any(
                    not track_excluded(track, previously_excluded) and planned._allowed(track)
                    and (track_excluded(track, excluded) or not source._allowed(track))
                    for track in planned.slots[slot]['tracks']
                )
                old_valid = bool(old and old['tracks'] and all(
                    not track_excluded(track, excluded) and source._allowed(track)
                    for track in old['tracks']))
                if lost_after_planning:
                    # Concurrent listens/blocks emptied a previously valid plan.
                    # Keep any still-valid prior offer and request a repair pass.
                    if not old_valid:
                        source.slots[slot] = None
                    return (None, slot)
                if old_valid:
                    # Preserve a still-valid non-empty offer rather than blanking the deck.
                    return ()
            before_keys = [track['key'] for track in branch['tracks']]
            old_keys = [track['key'] for track in old['tracks']] if old else []
            prior_active = old if result.active else result.planned.slots[source.active]
            source.slots[slot] = branch
            repaired = self._distinct_direction_heads(source, slot, prior_active)
            if slot in repaired:
                previous_heads = {
                    other['tracks'][0]['key']
                    for other_slot, other in enumerate(result.planned.slots)
                    if other_slot != slot and other and other['tracks']
                }
                stripped = before_keys[:len(before_keys) - len(branch['tracks'])]
                after_keys = [track['key'] for track in branch['tracks']]
                if all(key in previous_heads for key in stripped) and (
                    not after_keys or after_keys == old_keys
                ):
                    repaired.remove(slot)
            if not result.active and not branch['tracks'] and before_keys:
                old_valid = bool(old and old['tracks'] and all(
                    not track_excluded(track, excluded) and source._allowed(track)
                    for track in old['tracks']))
                source.slots[slot] = old if old_valid else None
                return (None, *repaired) if repaired else ()
            # prepare_direction() already hydrated branch['tracks'] on the reader;
            # merge cached references in memory instead of querying SQLite under self.lock.
            by_key = getattr(source.candidates, 'by_key', None)
            by_video = getattr(source.candidates, 'by_video', None)
            if by_key is not None:
                for track in branch['tracks']:
                    by_key.setdefault(track['key'], track)
                    if by_video is not None and (video := track.get('video_id')):
                        by_video.setdefault(video, track)
            donor = result.planned.candidates
            if hasattr(source.candidates, 'axes') and hasattr(donor, 'axes'):
                source.candidates.axes.update(donor.axes)
            if hasattr(source.candidates, '_credit_cache') and hasattr(donor, '_credit_cache'):
                for track in branch['tracks']:
                    if track['key'] in donor._credit_cache:
                        source.candidates._credit_cache.setdefault(track['key'], donor._credit_cache[track['key']])
            source._expiry(history.transition)
            if not result.active and source.decay.get(slot, history.transition + 1) <= history.transition:
                source._renew_expired(slot, history.transition)
            if not result.active or old is None:
                source.menu_id = result.planned.menu_id
                source.recurring_offer = result.planned.recurring_offer
            source.revision += 1
            source.context = result.planned.context
            self._set_offer_context(source, s, history)
            return (slot, *repaired)

    @staticmethod
    def _distinct_direction_heads(source, published_slot, prior_active):
        """Resolve only concrete head conflicts between independently read plans.

        The active saved prefix wins. Otherwise an already issued alternative
        wins over the arriving alternative. Keep every useful tail and refill
        the precise removals on a reader, rather than ranking on the writer or
        vetoing completed work because its planning snapshot changed.
        """
        order = [source.active, *(slot for slot in range(len(source.slots))
                  if slot not in (source.active, published_slot))]
        if published_slot != source.active:
            order.append(published_slot)
        active = source.slots[source.active]
        active_head = active['tracks'][:1] if active else []
        changed = active_head and (not prior_active or not prior_active['tracks']
                                  or prior_active['tracks'][0]['key'] != active_head[0]['key'])
        heads, openings, repaired = set(), [], []
        for slot in order:
            branch = source.slots[slot]
            if not branch:
                continue
            tracks = branch['tracks']
            first = 0
            while first < len(tracks) and tracks[first]['key'] in heads:
                first += 1
            # Only the active reader can race an alternative. Respect a
            # planner's deliberate artist fallback in a thin catalog. Retrying
            # the same known conflict could keep cutting a repaired preview.
            if (changed and slot != source.active and published_slot in (source.active, slot)
                    and first < len(tracks) and not radio_rotation.spaced([tracks[first]], active_head)):
                first = next((i for i in range(first, len(tracks))
                              if tracks[i]['key'] not in heads
                              and radio_rotation.artist_gap(tracks[i], openings) > radio_rotation.ARTIST_GAP), first)
            if first:
                branch['tracks'] = tracks[first:]
                repaired.append(slot)
            if branch['tracks']:
                heads.add(branch['tracks'][0]['key'])
                openings.append(branch['tracks'][0])
        return repaired

    def direction_lost_songs(self, s, result):
        """A concrete removal needs another pass after keeping useful output.

        A song can become heard or blocked while a replacement calculates,
        even when its previously visible offer remained valid. This follows
        that removal directly; a naturally short completed stream stays done.
        A picker can also exhaust its eligible pool. Songs already ineligible
        in the completed calculation are not new evidence for another pass.
        """
        source = s.directions
        excluded = source.retired | source.blocked
        planned = result.planned
        previously_excluded = planned.retired | planned.blocked
        if result.active:
            excluded |= source.continuation_excluded
            previously_excluded |= planned.continuation_excluded
        kept = {track['key'] for track in source.slots[result.slot]['tracks']}
        return any(track['key'] not in kept and
                   not track_excluded(track, previously_excluded) and planned._allowed(track) and
                   (track_excluded(track, excluded) or not source._allowed(track))
                   for track in planned.slots[result.slot]['tracks'])

    def seed_offer(self, candidates):
        tracks = candidates.seed_offer()
        if not tracks:
            return [], None
        context = getattr(candidates, 'choice_context', None) or {}
        from yt_playlist.rec import recurring_choices
        fit = getattr(candidates, 'seed_recurring', None)
        recurring = None
        if fit:
            captured, applied = fit
            recurring = recurring_choices.snapshot('radio_seed', captured, {
                track['video_id']: {'cues': recurring_choices.track_cues(track, candidates.axes),
                                    'baseline': track.get('_recurring_baseline'),
                                    'projected': track.get('_recurring_projected')}
                for track in tracks}, applied)
        prior = getattr(candidates, 'prior', {})
        return self._publish_seed_offer(tracks, context, recurring, candidates.tuning,
                                       lambda t: prior.get(t.get('_radio_mode'), {}).get(t['key']))

    def starter_offer(self):
        from yt_playlist.rec.radio_startup import starter_tracks

        with self.store.read_view() as reader:
            tracks, context, recurring = starter_tracks(reader, self.now_fn())
        check_stopping()
        if not tracks:
            return [], None
        return self._publish_seed_offer(tracks, context, recurring, radio_tuning.DEFAULTS,
                                       lambda track: track.get('score'))

    def _publish_seed_offer(self, tracks, context, recurring, tuning, score):
        menu_id = uuid4().hex
        tracks = [{**track, 'serving_context': {**track.get('serving_context', {}),
                   **musical_character.provenance(track)}} for track in tracks]
        measurement.record_recommendations(self.store, 'radio_seed', tracks,
            self.now_fn(), request_id=menu_id, ranker='radio-seed',
            provenance={'menu_id': menu_id, 'choice_unit': 'radio_session'})
        choice_evidence.safe_issue(self.store, "radio", [{"id": t.get("video_id") or t["key"], "position": i + 1,
            "tracks": [_evidence_track(t)], **_track_group_evidence(context, t.get('_radio_mode')), "intent": "seed",
            "score": score(t)}
            for i, t in enumerate(tracks)], self.now_fn(), opportunity_id=menu_id, recurring=recurring,
            context={**context, "radio": {"tuning": tuning, 'musical_policy': musical_character.VERSION}})
        return tracks, menu_id

    def prepare_menu_capture(self, s):
        branches = s.directions.public([], transition=s.transition)
        if not branches:
            return None
        menu_id = s.directions.exposure_id
        context = getattr(s.candidates, 'choice_context', None) or {}
        from yt_playlist.rec import recurring_choices
        fit = getattr(s.directions, 'recurring_offer', None)
        recurring = None
        if fit:
            planned_menu, captured, applied, scored_heads = fit
            if planned_menu != s.directions.menu_id:
                applied, scored_heads = None, {}
            axes = getattr(s.candidates, 'axes', {})
            options = {}
            for branch in branches:
                if not branch['tracks']:
                    continue
                head = branch['tracks'][0]
                option = {'cues': recurring_choices.track_cues(head, axes), 'label': branch['label'],
                          'artists': branch['artists'], 'head': head['key'],
                          'baseline': None, 'projected': None}
                scored_head, baseline, projected = scored_heads.get(branch['id'], (None, None, None))
                # A retained heading or a changed first song can carry an old
                # score on the track. Only use scores from this planning pass.
                if scored_head == head['key']:
                    option.update(baseline=baseline, projected=projected, score_offer=menu_id)
                options[branch['id']] = option
            recurring = recurring_choices.snapshot('radio_switch', captured, options, applied)
            recurring['source'] = next((branch['id'] for branch in branches if branch['active']), None)
        options_payload = [{"id": branch["id"],
            "position": branch["slot"] + 1, "active": branch["active"],
            "tracks": [_evidence_track(track) for track in branch["tracks"]],
            **_track_group_evidence(context, branch.get('cluster_id') or (branch['tracks'] or [{}])[0].get('_radio_mode')),
            "intent": "direction"}
            for branch in branches]
        capture_context = {**context, "radio": {"tuning": dict(s.candidates.tuning),
            'musical_policy': musical_character.VERSION,
            "now": dict(s.candidates.now_posterior), "now_sampled_at": s.candidates.now_sampled_at,
            "history": [t["key"] for t in s.heard]}}
        return {'menu_id': menu_id, 'episode_id': s.episode_id, 'options': options_payload,
                'recurring': recurring, 'context': capture_context}

    def write_menu_capture(self, snapshot, *, now=None):
        if snapshot is None:
            return
        choice_evidence.safe_issue(self.store, "radio", snapshot['options'],
            self.now_fn() if now is None else now,
            opportunity_id=snapshot['menu_id'], episode_id=snapshot['episode_id'], reuse=True,
            recurring=snapshot['recurring'], context=snapshot['context'])

    def capture_menu(self, s):
        self.write_menu_capture(self.prepare_menu_capture(s))

    def seen(self, s, menu_id):
        """Return response fields and bounded enrichment work for a newly visible menu."""
        with self.lock:
            if not s or not s.directions or menu_id != s.directions.menu_id:
                return {"ok": False, "stale": True}, ()
            branches = s.directions.public([], transition=s.transition)
            if not branches:
                return {"ok": True}, ()
            exposure_id = s.directions.exposure_id
            if exposure_id in s.seen_menus:
                return {"ok": True}, ()
            s.seen_menus.add(exposure_id)
            menu_capture = self.prepare_menu_capture(s)
            now = self.now_fn()
            radio_journal.offered(s.journal, menu_capture, now)
            visible_ids = [branch["id"] for branch in branches]
            items = [{**track, "lane": branch["id"], "serving_context": {**track.get('serving_context', {}),
                **musical_character.provenance(track),
                "proposal_id": branch["id"], "slot": branch["slot"],
                "sequence_position": index + 1, "active": branch["active"]}}
                for branch in branches for index, track in enumerate(branch["tracks"])]
            provenance = {"episode_id": s.episode_id, "menu_id": menu_id,
                "tuning": dict(s.candidates.tuning), "revision": s.directions.revision,
                "history_len": len(s.heard), "choice_unit": "radio_session"}
            candidate_view = s.candidate_view()
            history_view = s.history_view()
            slot = selected_slot(s)
        # Journal capture and read-only impression enrichment run outside
        # session/operation locks and off the single SQLite writer thread.
        self.write_menu_capture(menu_capture, now=now)
        choice_evidence.safe_respond(self.store, exposure_id, "visible", now,
                                    visible=visible_ids, details={'panel_only': True})
        measurement.record_recommendations(self.store, "radio_directions", items,
            now, request_id=exposure_id, ranker="radio-session", provenance=provenance)
        keys = tuple(dict.fromkeys(t["key"] for t in self.policy.metadata_tracks(
            candidate_view, history_view, slot)
            if not t.get("genre") or not t.get("year")))
        return {"ok": True}, keys
