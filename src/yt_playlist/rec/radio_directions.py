"""Four stable, session-scoped continuations. No playlist or database writes."""
from collections import Counter
from contextlib import nullcontext
from copy import deepcopy
import random
from uuid import uuid4

from yt_playlist.util import genre_map
from yt_playlist.util.version_policy import VersionSelection, freshness_key
from yt_playlist.core.work_diagnostics import work_span
from yt_playlist.rec import radio_intensity, radio_rotation, radio_tuned
from yt_playlist.rec.radio_genres import GenrePolicy, genre
from yt_playlist.rec.radio_identity import excluded as track_excluded
from yt_playlist.rec.radio_restored import RestoredCandidates

DEPTH = 6
DECAY_TRANSITIONS = 3
INITIAL_DECAY_TRANSITIONS = (5, 4, 3)


def draw_roles(slots, rng=random):
    """One regeneration, even when the previews will publish one at a time.

    A single alternative gets equal odds. Two get distinct roles and three
    cover all roles. Never draw for the active stream or persist these roles.
    """
    roles = rng.sample(('adjacent', 'nearby', 'distant'), len(slots))
    return dict(zip(slots, roles, strict=True))


def decay_progress(deadline, transition):
    """Compare remaining song changes on one scale, independent of content repairs."""
    total = max(INITIAL_DECAY_TRANSITIONS)
    return {"decay_remaining": total if deadline is None else max(0, deadline - transition),
            "decay_total": total}


class RadioDirections:
    """Offer four cohesive continuations so the listener can steer playback.

    Build from recent listening. Keep the active stream and one alternative
    close to the current listening context. Guide the other two toward separate
    destinations, one beyond the immediate neighbors and one farther away.
    The visible songs should give the listener meaningfully different routes,
    even when the destinations are outside the reachable neighborhood.
    """

    def __init__(self, candidates, seed):
        self.candidates = candidates
        self.active = 0
        self.slots = [None] * 4
        # Menu state owns its values. Candidate/history metadata is hydrated
        # during planning; those reads must not mutate the live menu and make
        # an otherwise current first plan appear superseded.
        self.seed = deepcopy(seed)
        self.blocked = set()
        self.retired = set()
        self.continuation_excluded = set()
        self.feedback = {}
        self.revision = 0
        self.menu_id = uuid4().hex
        self.context = None
        self.decay = {}
        self.filling = False
        # Transient work belongs to the stream it prepares. A replacement keeps
        # the previous offer visible; a refill keeps its choice identity.
        self.pending = {}
        self.energy_start = None
        self.version_occupied = set()
        self.offer_time = None
        self.session_started_at = None
        self.observed_plays = 0
        self.recurring_offer = None

    def _version_policy(self):
        reader = getattr(self.candidates, 'read_store', None)
        if reader is None:
            reader = getattr(self.candidates, 'store', None)
        catalog = getattr(reader, 'tracks', None)
        custom = getattr(self.candidates, 'version_policy', None)
        query = custom or getattr(catalog, 'version_policy', None)
        if custom is None and callable(query):
            prepared = getattr(self.candidates, 'prepared', None)
            if getattr(prepared, 'current_reader', None) is not None:
                return catalog, prepared.planning_fact('radio-version-policy', query)
        return catalog, query() if callable(query) else None

    def snapshot(self):
        """Detach mutable menu state without copying the shared candidate model."""
        return deepcopy(self, {id(self.candidates): self.candidates})

    def _allowed(self, track):
        share = getattr(self.candidates, 'tuning', {}).get('energy', .5)
        return (not track_excluded(track, self.blocked)
                and (track.get('_radio_relaxed_intensity') == round(share, 4)
                     or radio_intensity.allows(track, share)))

    @staticmethod
    def _genre_allows(genres, track):
        if genres.allows(track):
            return True
        if not genres.pinned:
            return False
        return track.get('_radio_relaxed_genre') == (genres.key(genres.current) or True)

    def _genres(self, history, *, current=None):
        theme = getattr(self.candidates, 'tuning', {}).get('theme', .5)
        return GenrePolicy(theme, history, current=current, axes=getattr(self.candidates, 'axes', None))

    def mix_position(self, history):
        if self.energy_start is not None:
            return max(0, len(history) - self.energy_start)
        if getattr(self.candidates, 'tuning', {}).get('energy', .5) != .5:
            return max(0, len(history) - 1)
        return None

    def continue_sequence(self, history, prefix, anchor, excluded, *, depth=DEPTH, reserved=(),
                          picker=None, prepared=False, allow_relax=True, head_excluded=()):
        """Extend an unsent branch using the current candidate and feedback policy."""
        current = history[-1] if history else anchor
        genres = self._genres(history, current=current)
        catalog, versions = self._version_policy()
        selected = {*self.version_occupied, *(t['key'] for t in history)}
        selection = VersionSelection(versions, existing=selected)
        proposal = [t for t in prefix if self._genre_allows(genres, t)
                    and (t.get('_radio_replay') or selection.take(t['key']))]
        intensity_active = self.mix_position(history) is not None
        destination = proposal[-1] if proposal and intensity_active else anchor
        excluded = set(excluded) | self.blocked | self.retired
        version_blocked = set()
        if selection.memberships:
            initial_keys = selected | {t['key'] for t in proposal}
            if (versions and versions.get('destination_recordings')) or any(
                    k in selection.memberships for k in initial_keys):
                version_blocked = set(catalog.version_exclusion_videos(initial_keys, versions))
        stream = (self.candidates.streams.stream_picker(self.candidates.cluster_for(anchor), anchor=anchor)
                  if prepared and len(proposal) < depth else None)
        while len(proposal) < depth:
            sequence = history + proposal
            blocked = excluded | version_blocked if version_blocked else excluded
            position = self.mix_position(sequence)
            if picker is not None:
                pick = picker(sequence, destination, self.feedback, blocked, current, position, reserved)
            else:
                pick = stream(sequence, destination, self.feedback, blocked) if stream else None
                if pick is None:
                    hard_excluded = self.blocked | {t['key'] for t in proposal}
                    if not proposal and head_excluded:
                        hard_excluded |= set(head_excluded)
                    pick = self.candidates.next_track(sequence, target=destination,
                        feedback=self.feedback, excluded=blocked, current=current,
                        destination=[(t['key'], t['video_id']) for t in sequence],
                        recipe={'surface': 'radio', 'tuning': dict(getattr(self.candidates, 'tuning', {}))}, policy='source',
                        mix_position=position, reserved=reserved,
                        hard_excluded=hard_excluded,
                        allow_relax=allow_relax)
            if pick is None:
                break
            if pick.get('_radio_replay'):
                if any(t['key'] == pick['key'] for t in proposal):
                    break
            elif not selection.take(pick['key']):
                break
            proposal.append(pick)
            if selection.memberships and pick['key'] in selection.memberships:
                version_blocked.update(catalog.version_exclusion_videos((pick['key'],), versions))
            if intensity_active:
                destination = pick
        return proposal

    def _label(self, tracks, anchor):
        axes = getattr(self.candidates, 'axes', None)
        families = Counter(axes.get(t.get('genre'), (None, None))[0] if axes is not None
                           else genre_map.family(t.get('genre')) for t in tracks)
        families.pop(None, None)
        families.pop("", None)
        family = families.most_common(1)[0][0] if families else None
        artists = list(dict.fromkeys(t.get("artist") for t in tracks if t.get("artist")))
        return (family or anchor.get("genre") or anchor.get("artist") or "Keep exploring",
                " · ".join(artists[:2]))

    def _alternate_roles(self, slots):
        """Draw roles for this regeneration only, with equal odds per slot.

        Draw without replacement when rebuilding several alternatives so a
        full rebuild covers all three approaches. Retained alternatives keep
        their songs. Roles stay out of saved state and the UI.
        """
        if not slots or not getattr(self.candidates, 'can_route_streams', False):
            return {}
        return draw_roles(slots, self.candidates.rng)

    def _compare_streams(self, rows, slot, history):
        """Prefer different performers across each visible row, especially the opening."""
        rows.clear()
        for other, branch in enumerate(self.slots):
            if other != slot and branch:
                for index, track in enumerate(branch['tracks'], len(history)):
                    rows.setdefault(index, []).append(track)

    def _guided_tracks(self, role, history, prefix, anchor, excluded, depth, *, picker=None,
                       recurring=None, record_recurring=False, guide_entries):
        if role not in ('nearby', 'distant'):
            return []
        guide = self.candidates.streams.stream_bridge(history, anchor,
            set(excluded) | self.blocked | self.retired | {track['key'] for track in prefix},
            distant=role == 'distant', picker=picker, recurring=recurring, record_recurring=record_recurring,
            energy=self.mix_position(history) is not None, avoid_entries=guide_entries)
        if guide is None:
            return []
        tracks = self.continue_sequence(history, prefix, anchor, excluded, depth=depth, picker=guide)
        if len(tracks) != depth:
            return []
        if len(prefix) < depth:
            guide_entries.add(self.candidates.cluster_for(tracks[len(prefix)]))
        return tracks

    @work_span("radio: plan local directions")
    def update(self, history, scheduled, transition, *, force=False, depth=DEPTH):
        """Extend the active stream and refresh inactive streams on staggered deadlines.

        During normal playback, the active stream keeps its eligible preview
        songs in order and adds one song at the end as playback advances. Only
        the active stream feeds the playback queue, one song at a time.

        Each inactive stream has its own expiry measured in song transitions.
        Refresh the oldest expired alternative on a transition and keep the
        other previews until they expire or become invalid. Feedback, content
        repairs and explicit retuning leave those deadlines in place. Only
        expiry starts another countdown; polling never restarts it.
        """
        candidates = (self.candidates.planning_model() if isinstance(self.candidates, RestoredCandidates)
                      else self.candidates)
        prepared = getattr(candidates, 'prepared', None)
        with (prepared.planning_read() if prepared is not None else nullcontext(),
              radio_rotation.stream_comparison() as rows):
            return self._update(history, scheduled, transition, force=force, depth=depth, rows=rows)

    def _update(self, history, scheduled, transition, *, force=False, depth=DEPTH, only=None,
                rows, draw=None):
        catalog, versions = self._version_policy()
        context = (tuple(t["key"] for t in history[-8:]),
                   tuple(t["key"] for t in scheduled), transition, self.active,
                   frozenset(self.blocked), frozenset(self.retired), genre(history[-1]) if history else "",
                   frozenset(self.continuation_excluded), freshness_key(versions),
                   frozenset(self.feedback.items()))
        if only is None and not force and context == self.context:
            return False
        fit = getattr(self.candidates, 'recurring_now', None)
        captured, recurring = (fit('radio_switch', self.offer_time, history, self.session_started_at,
                                   observed_plays=self.observed_plays)
                               if self.offer_time is not None and callable(fit) else (None, None))
        recurring_applied = None
        scored_heads = {}
        refresh_slot = self._expiry(transition)
        changed = False
        played = {t["key"] for t in history}
        active = self.slots[self.active]
        anchor = active["anchor"] if active else self.seed
        genres = (GenrePolicy(self.candidates.tuning.get('theme', .5), history)
                  if isinstance(self.candidates, RestoredCandidates) and not self.candidates.model_ready
                  else self._genres(history))
        if genres.pinned and history:
            anchor = history[-1]
        old = active["tracks"] if active else []
        credits = getattr(self.candidates, '_artist_credits', None)
        if credits is not None:
            # Saved choices can predate current collaborator credits. Refresh the
            # small visible window before deciding which suggestions survive.
            visible = [track for branch in self.slots if branch for track in branch['tracks']]
            credits([*history[-radio_rotation.ARTIST_GAP:], *scheduled, *visible], refresh=True)
        position = self.mix_position(history)
        if only is None and depth == 1 and hasattr(self.candidates, 'streams'):
            excluded = played | self.blocked | self.retired | self.continuation_excluded
            if versions and versions['confirmed_memberships']:
                excluded |= catalog.version_exclusion_videos(
                    self.version_occupied | {t['key'] for t in history + scheduled}, versions)
            heads = self.candidates.streams.tuned_heads(history, anchor, excluded, self.feedback, mix_position=position)
            if heads is not None:
                if scheduled:
                    # A confirmed queue head can be the listener's explicit choice.
                    # Filling a fresh tuning menu must keep that saved successor.
                    head = scheduled[0]
                    heads = [head, *(track for track in heads if track['key'] != head['key'])][:4]
                for slot, track in zip([self.active, *(slot for slot in range(4) if slot != self.active)], heads):
                    self.slots[slot] = self._proposal(track, [track])
                    if slot == refresh_slot:
                        self._renew_expired(slot, transition)
                self.revision += 1
                self.menu_id = uuid4().hex
                self.context = context
                self.recurring_offer = (self.menu_id, captured, None, scored_heads) if captured else None
                self.filling = True
                return True
        prepared = position is None and getattr(self.candidates, 'prepared_streams', False)
        proposal = old
        if only is None or only == self.active:
            self._compare_streams(rows, self.active, history)
            proposal = self._active_tracks(history, scheduled, anchor, force=force, depth=depth,
                                           prepared=prepared)
            if active is None or [t["key"] for t in old] != [t["key"] for t in proposal] or force:
                self.slots[self.active] = self._proposal(anchor, proposal)
                changed = True
        used = played | self.retired | {t["key"] for t in proposal}
        anchors = [self.slots[self.active]['anchor'] if self.slots[self.active] else anchor]
        heads = {proposal[0]['key']} if proposal else set()
        if only is not None:
            # A one-stream replacement keeps the other issued offers. Even a
            # forced retune must reserve their heads; the old all-stream pass
            # accumulated these as it visited each alternative in order.
            heads.update(branch['tracks'][0]['key'] for slot, branch in enumerate(self.slots)
                         if slot != only and branch and branch['tracks'])
            used.update(heads)

        current_played = {history[-1]['key']} if history else set()

        def stale(slot, branch):
            return (branch is None or not branch['tracks'] or force or slot == refresh_slot
                    or genres.pinned and (not self._genre_allows(genres, branch['anchor'])
                                          or any(not self._genre_allows(genres, t) for t in branch['tracks']))
                    or any(track_excluded(t, self.blocked | current_played if t.get('_radio_replay')
                                          else played | self.retired)
                           or not self._allowed(t) for t in branch['tracks'])
                    or changed and any(not t.get('_radio_replay') and track_excluded(t, used)
                                       for t in branch['tracks']))

        alternatives = [slot for slot in range(4) if slot != self.active and (only is None or slot == only)]
        refill = [slot for slot in alternatives if stale(slot, self.slots[slot])]
        guide_entries = set()
        if draw is not None and refill and getattr(self.candidates, 'can_route_streams', False):
            role, guide_entries = draw
            roles = {only: role}
        else:
            roles = self._alternate_roles(refill) if depth == DEPTH else {}
        pools, retained_anchors = {}, []
        if prepared:
            retained = [branch for slot, branch in enumerate(self.slots)
                        if slot != self.active and slot not in refill and branch]
            retained_anchors = [branch['anchor'] for branch in retained]
            adjacent = [slot for slot in refill if roles.get(slot, 'adjacent') == 'adjacent']
            if adjacent:
                excluded = used | self.blocked | {t['key'] for branch in retained for t in branch['tracks']}
                options = self.candidates.streams.alternative_pools(history, anchors[0], retained_anchors, len(adjacent),
                    excluded, depth, **({'recurring': recurring} if recurring else {}))
                pools = dict(zip(adjacent, options))
        fill_picker = (radio_tuned.tuned_fill_picker(self.candidates, history, energy=position is not None)
                       if any(role != 'adjacent' for role in roles.values())
                       and getattr(self.candidates, '_tuning_read', False)
                       else None)
        for slot in alternatives:
            self._compare_streams(rows, slot, history)
            old = self.slots[slot]
            if slot in refill:
                reserved = {t["key"] for other, branch in enumerate(self.slots)
                            if other not in (slot, self.active) and branch and not force for t in branch["tracks"]}
                exclusions = used | reserved
                pool = pools.get(slot)
                tracks = self._guided_tracks(roles.get(slot), history, [], anchor, exclusions, depth,
                    picker=fill_picker, recurring=recurring, record_recurring=bool(captured), guide_entries=guide_entries)
                if fill_picker is not None and tracks:
                    radio_tuned.finish_tuned_fill(self.candidates, tracks)
                target = tracks[0] if tracks else None
                scores = None
                if pool is not None:
                    previous = list({t['key']: t for t in [*anchors, *retained_anchors]}.values())
                    target = self.candidates.streams.next_in_pool(pool, history, None, self.feedback,
                        exclusions | self.blocked | {t['key'] for t in previous}, other_anchors=previous,
                        mix_position=position, require_spacing=True,
                        **({'recurring': recurring, 'record_recurring': True} if captured else {}))
                if target is not None and '_recurring_baseline' in target:
                    recurring_applied = recurring or recurring_applied
                    scores = (target['key'], target['_recurring_baseline'], target['_recurring_projected'])
                if target is None:
                    target = self.candidates.direction_anchor(history, anchors, excluded=exclusions | self.blocked,
                                                               feedback=self.feedback, mix_position=position,
                                                               hard_excluded=self.blocked, allow_relax=False)
                if target is None:
                    # A small library can share songs across alternatives; each
                    # individual continuation still contains no repeats.
                    exclusions = played | self.retired | heads
                    target = self.candidates.direction_anchor(history, anchors,
                        excluded=exclusions | self.blocked, feedback=self.feedback, mix_position=position,
                        hard_excluded=self.blocked, allow_relax=False)
                if target is None:
                    # Relax tuning constraints while still keeping stream heads distinct.
                    exclusions = played | self.retired | heads
                    target = self.candidates.direction_anchor(history, [],
                        excluded=exclusions | self.blocked, feedback=self.feedback, mix_position=position,
                        hard_excluded=self.blocked | heads, allow_relax=True)
                if target is None:
                    # Last resort for tiny libraries with fewer than four distinct songs: share heads.
                    exclusions = played | self.retired
                    target = self.candidates.direction_anchor(history, [],
                        excluded=exclusions | self.blocked, feedback=self.feedback, mix_position=position,
                        hard_excluded=self.blocked, allow_relax=True)
                if target is None:
                    tracks = []
                    target = anchor
                elif not tracks:
                    tracks = self.continue_sequence(history, [target], target, exclusions,
                                                    depth=depth, prepared=prepared, allow_relax=False)
                    if len(tracks) < depth:
                        # An exclusive anchor need not have six exclusive tracks.
                        tracks = self.continue_sequence(history, tracks, target, (), depth=depth, prepared=prepared,
                                                        allow_relax=True)
                branch = self.slots[slot] = self._proposal(target, tracks)
                if scores is not None:
                    scored_heads[branch['id']] = scores
                if slot == refresh_slot:
                    self._renew_expired(slot, transition)
                changed = True
            else:
                # New listening can change spacing before this stream expires.
                # Keep its anchor, valid songs and original deadline.
                tracks = old['tracks']
                prefix = radio_rotation.spaced_prefix(tracks, history)
                if len(prefix) < len(tracks) or len(prefix) < depth or only == slot:
                    reserved = {t['key'] for other, branch in enumerate(self.slots)
                                if other not in (slot, self.active) and branch for t in branch['tracks']}
                    repaired = self.continue_sequence(history, prefix, old['anchor'], used | reserved,
                                                      depth=depth, prepared=prepared, allow_relax=False)
                    if not repaired:
                        repaired = self.continue_sequence(history, prefix, old['anchor'],
                                                          played | self.retired | heads,
                                                          depth=depth, prepared=prepared, allow_relax=False)
                    if not repaired:
                        repaired = self.continue_sequence(history, prefix, old['anchor'],
                                                          played | self.retired | heads,
                                                          depth=depth, prepared=prepared, allow_relax=True,
                                                          head_excluded=heads)
                    if repaired and len(repaired) < depth:
                        repaired = self.continue_sequence(history, repaired, old['anchor'], (),
                                                          depth=depth, prepared=prepared, allow_relax=True)
                    elif not repaired:
                        repaired = self.continue_sequence(history, prefix, old['anchor'], (),
                                                          depth=depth, prepared=prepared, allow_relax=True)
                    if len(radio_rotation.spaced_prefix(repaired, history)) > len(prefix) or len(repaired) > len(tracks):
                        self.slots[slot] = self._proposal(old['anchor'], repaired)
                        changed = True
            branch = self.slots[slot]
            anchors.append(branch["anchor"])
            used.update(t["key"] for t in branch["tracks"])
            if branch['tracks']:
                heads.add(branch['tracks'][0]['key'])
        if changed:
            self.revision += 1
            self.menu_id = uuid4().hex
            self.recurring_offer = (self.menu_id, captured, recurring_applied, scored_heads) if captured else None
        self.context = context
        self.filling = depth < DEPTH
        return changed

    def _expiry(self, transition):
        """Maintain the ordinary staggered rotation without doing any picking."""
        if not self.decay:
            unused = [slot for slot in range(4) if slot != self.active]
            self.decay = {slot: transition + takes
                          for slot, takes in zip(unused, INITIAL_DECAY_TRANSITIONS)}
        vacant = self.decay.pop(self.active, None)
        # Preserve the other deadlines when switching streams. A demoted active
        # stream takes the vacant beat; it does not reset all three timers.
        occupied = set(self.decay.values())
        for slot in range(4):
            if slot == self.active or slot in self.decay:
                continue
            deadline = vacant if vacant is not None and vacant > transition else transition + 1
            while deadline in occupied:
                deadline += 1
            self.decay[slot] = deadline
            occupied.add(deadline)
        expired = [slot for slot, deadline in self.decay.items() if deadline <= transition]
        return min(expired, key=lambda slot: self.decay[slot]) if expired else None

    def _active_tracks(self, history, scheduled, anchor, *, force, depth, prepared):
        active = self.slots[self.active]
        old = active['tracks'] if active else []
        played = {t['key'] for t in history}
        position = self.mix_position(history)
        scheduled_ids = {t["key"] for t in scheduled}
        # The scheduled prefix comes from the confirmed playback queue. Old
        # preview songs are tentative and only carried into ordinary updates.
        prefix = list(scheduled)
        if not force:
            unavailable = played | scheduled_ids | self.retired | self.continuation_excluded
            for track in old:
                if track_excluded(track, unavailable) or not self._allowed(track):
                    continue
                # Reconsider saved suggestions against the heard and committed queue,
                # even if the resume had to load catalog candidates without groups.
                if radio_rotation.artist_gap(track, history + prefix) <= radio_rotation.ARTIST_GAP:
                    break
                prefix.append(track)
        reserved = {t["key"] for slot, branch in enumerate(self.slots)
                    if slot != self.active and branch and not force for t in branch["tracks"]}
        excluded = self.continuation_excluded | reserved if position is None else self.continuation_excluded
        proposal = self.continue_sequence(history, prefix[:depth], anchor, excluded, depth=depth, prepared=prepared,
                                          reserved=reserved if position is not None else (),
                                          allow_relax=not (position is None and reserved))
        if position is None and len(proposal) < depth:
            proposal = self.continue_sequence(history, proposal, anchor, self.continuation_excluded,
                                              depth=depth, prepared=prepared, allow_relax=True)
        return proposal

    def work_slots(self, history, transition, *, force=False):
        """Route an ordinary playback/tuning event to its independent stream work.

        This is the same expiry and eligibility policy used by update(), not a
        poller looking for short previews. Queue growth requests the active
        continuation again through its normal event chain.
        """
        expired = self._expiry(transition)
        played = {track['key'] for track in history} | self.retired
        genres = (GenrePolicy(self.candidates.tuning.get('theme', .5), history)
                  if isinstance(self.candidates, RestoredCandidates) and not self.candidates.model_ready
                  else self._genres(history))
        slots = [self.active]
        current_played = {history[-1]['key']} if history else set()
        for slot, branch in enumerate(self.slots):
            if slot == self.active:
                continue
            if (force or branch is None or len(branch['tracks']) < DEPTH or slot == expired or self.filling
                    or any(track_excluded(track, self.blocked | current_played if track.get('_radio_replay')
                                          else played)
                           or not self._allowed(track) for track in branch['tracks'])
                    or genres.pinned and (not self._genre_allows(genres, branch['anchor'])
                        or any(not self._genre_allows(genres, track) for track in branch['tracks']))
                    or radio_rotation.spaced_prefix(branch['tracks'], history) != branch['tracks']):
                slots.append(slot)
        return slots

    @work_span('radio: plan one stream')
    def update_slot(self, slot, history, scheduled, transition, *, force=False, draw=None):
        """Use the ordinary planner, calculating only the named stream.

        Active continuations preserve their visible choice ID. Stale alternatives
        become new offers; repairs retain useful songs through the ordinary
        continuation picker, independently of the active refill.
        """
        prepared = getattr(self.candidates, 'prepared', None)
        previous = self.slots[slot]
        with (prepared.planning_read() if prepared is not None else nullcontext(),
              radio_rotation.stream_comparison() as rows):
            self._update(history, scheduled, transition,
                         force=force, only=slot, draw=draw, rows=rows)
        if slot == self.active and previous is not None:
            self.slots[slot]['id'] = previous['id']

    def _renew_expired(self, slot, transition):
        # Repairs and retuning keep their place in the rotation. Only an
        # expired stream starts another countdown, on an unoccupied beat.
        occupied = {deadline for other, deadline in self.decay.items() if other != slot}
        self.decay[slot] = max(deadline for deadline in
            range(transition + 1, transition + DECAY_TRANSITIONS + 1) if deadline not in occupied)

    def fill(self, history, *, selected):
        """Extend the first songs just published by Apply, keeping their choice IDs."""
        prepared = getattr(self.candidates, 'prepared', None)
        with (prepared.planning_read() if prepared is not None else nullcontext(),
              radio_rotation.stream_comparison() as rows):
            intensity_active = self.mix_position(history) is not None
            picker = None
            if getattr(self.candidates, '_tuning_read', False):
                self.candidates.tuning_inputs(history[-8:], self.candidates.eligibility_at)
                picker = radio_tuned.tuned_fill_picker(self.candidates, history, energy=intensity_active)
            used = {track['key'] for branch in self.slots if branch for track in branch['tracks']}
            played = {track['key'] for track in history} | self.retired
            refill = [slot for slot, branch in enumerate(self.slots) if slot != self.active and branch
                      and sum(not track_excluded(track, played | self.blocked) for track in branch['tracks']) < DEPTH]
            roles = self._alternate_roles(refill)
            guide_entries = set()
            for slot in (selected, *(slot for slot in range(4) if slot != selected)):
                self._compare_streams(rows, slot, history)
                branch = self.slots[slot]
                if branch is None:
                    continue
                prefix = branch['tracks']
                prefix = [track for track in prefix if not track_excluded(track, played | self.blocked)]
                excluded = used - {track['key'] for track in prefix}
                reserved = ()
                if slot == self.active:
                    if intensity_active:
                        reserved, excluded = excluded, set()
                    excluded.update(self.continuation_excluded)
                    prefix = [track for track in prefix if not track_excluded(track, self.continuation_excluded)]
                tracks = self._guided_tracks(roles.get(slot), history, prefix, branch['anchor'], excluded, DEPTH,
                                            picker=picker, guide_entries=guide_entries)
                if not tracks:
                    tracks = self.continue_sequence(history, prefix[:DEPTH], branch['anchor'], excluded,
                                                    reserved=reserved, picker=picker,
                                                    allow_relax=slot == self.active or not excluded)
                if len(tracks) < DEPTH:
                    if picker is not None and slot != self.active:
                        tracks = self.continue_sequence(history, tracks, branch['anchor'], (), picker=picker,
                                                        allow_relax=True)
                    if len(tracks) < DEPTH:
                        # A small or strictly-tuned pool shares songs across directions
                        # before falling back to relaxed constraints.
                        tracks = self.continue_sequence(history, tracks, branch['anchor'],
                                                        self.continuation_excluded if slot == self.active else (),
                                                        reserved=reserved, allow_relax=True)
                branch['tracks'] = tracks
                used.update(track['key'] for track in tracks)
            if picker is not None:
                tracks = (track for branch in self.slots if branch for track in branch['tracks'])
                radio_tuned.finish_tuned_fill(self.candidates, tracks)
        self.filling = False
        self.revision += 1

    def _proposal(self, anchor, tracks):
        if tracks and self.mix_position(()) is not None:
            anchor = tracks[-1]
        label, artists = self._label(tracks, anchor)
        cluster = self.candidates.cluster_for(anchor)
        label = self.candidates.modes.get(cluster, {}).get("label") or label
        return {"id": uuid4().hex, "anchor": anchor, "tracks": tracks,
                "label": label, "artists": artists, "cluster_id": cluster}

    def find(self, proposal_id):
        return next(((slot, branch) for slot, branch in enumerate(self.slots)
                     if branch and branch["id"] == proposal_id), (None, None))

    @property
    def exposure_id(self):
        return f'{self.menu_id}:heads' if self.filling else self.menu_id

    def activate(self, proposal_id):
        slot, branch = self.find(proposal_id)
        if branch is not None:
            self.active = slot
        return branch

    def public(self, scheduled, *, transition):
        """Display expiry against the session's playback count, even during planning."""
        saved = {t["key"] for t in scheduled if not t.get('_radio_replay')}
        branches = [(slot, branch or {'id': f'pending-{slot}', 'label': '', 'artists': '', 'tracks': []})
                    for slot, branch in enumerate(self.slots) if branch or slot in self.pending]
        return [{"id": branch["id"], "slot": slot, "active": slot == self.active,
                 "cluster_id": branch.get("cluster_id"),
                 **decay_progress(self.decay.get(slot), transition),
                 "label": branch["label"], "artists": branch["artists"], "filling": self.filling,
                 "preparing": self.pending.get(slot) == 'replacement',
                 "more_pending": self.pending.get(slot) == 'refill',
                 "tracks": [{**t, "saved": t["key"] in saved} for t in branch["tracks"]]}
                for slot, branch in branches]
