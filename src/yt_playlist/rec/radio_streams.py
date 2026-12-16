"""Plan continuations and alternative routes through one candidate model."""
import math

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.rec import radio_intensity, radio_ranking, radio_rotation, radio_tuned
from yt_playlist.rec.radio_genres import GenrePolicy
from yt_playlist.rec.radio_identity import excluded as track_excluded
from yt_playlist.util import genre_map

STREAM_DESTINATION_DISTANCE = 12


class StreamPlanner:
    def __init__(self, model):
        self.model = model

    def _stream_paths(self, start, *, avoid_entries=()):
        distances = {start: (start,)}
        pending = [start]
        with self.model.prepared.planning_read():
            # Near/far guides compare routes across the playable groups. Read
            # that set together here, when a guide is actually being planned,
            # instead of preloading it during foreground input capture or
            # issuing one query for every visited group.
            self.model._read_frontier(self.model.cluster_members)
            while pending:
                check_cancellable_work()
                frontier, pending = pending, []
                for group in frontier:
                    path = distances[group]
                    for neighbor in self.model._neighbours(group):
                        if (neighbor in self.model.cluster_members and neighbor not in distances
                                and (group != start or neighbor not in avoid_entries)):
                            distances[neighbor] = (*path, neighbor)
                            if len(distances[neighbor]) < STREAM_DESTINATION_DISTANCE:
                                pending.append(neighbor)
        return distances

    def _stream_link_affinity(self, left, right):
        left, right = self.model.modes.get(left, {}), self.model.modes.get(right, {})
        family = max((1 - genre_map.family_distance(a, b)
                      for a, _ in left.get('families', ()) for b, _ in right.get('families', ())), default=0.)
        a, b = left.get('medians', {}), right.get('medians', {})
        differences = [abs(a[dimension] - b[dimension]) for dimension in a.keys() & b.keys()]
        sound = 1 - sum(differences) / len(differences) if differences else 0.
        return family, sound

    def _stream_crossing(self, start, destination, paths, local):
        """Join the two neighborhoods using their strongest musical connection."""
        entries = [group for group in self.model._neighbours(start) if len(paths.get(group, ())) == 2] or [start]
        arrivals = [group for group in self.model._neighbours(destination)
                    if group in self.model.cluster_members and group not in local and group != destination]
        approach, arrival = max(((entry, group) for entry in entries for group in arrivals or [destination]),
                                key=lambda pair: self._stream_link_affinity(*pair))
        return (*paths[approach], arrival, destination) if arrival != destination else (*paths[approach], destination)

    def stream_bridge(self, history, anchor, excluded, *, distant, picker=None, recurring=None,
                      record_recurring=False, energy=False, avoid_entries=()):
        """Guide the next six picks toward a temporary reference recording.

        Search beyond the immediate neighbors of the recent listening context.
        Pace movement through the group waypoints over a twelve-song horizon.
        A destination group can appear in the preview. The reference recording
        itself is excluded and carries no commitment to play it later.

        When both guides are being built, use a different opening group where
        possible. If the neighbor search cannot connect to the destination,
        bridge the neighborhoods using genre relationships and measured sound.
        """
        self.model.refresh_exclusions()
        start = self.model._context(history) if history else self.model.cluster_for(anchor)
        genres = GenrePolicy(self.model.tuning['theme'], history, current=history[-1] if history else anchor,
                             axes=self.model.axes)
        paths = self.model.prepared.planning_fact(('radio-stream-paths', start), lambda: self._stream_paths(start))
        local = set(self.model.continuation_groups(start))
        groups = sorted(self.model.cluster_members.keys() - local, key=lambda group: (
            len(paths[group]) if group in paths else math.inf, -self.model._group_affinity(start, group), group))
        if distant:
            groups.reverse()

        ranked = None
        if picker is not None:
            pinned = genres.key(genres.current) if genres.pinned else None
            rows = radio_tuned.fill_ranks(self.model, energy, pinned)
            used = {track['key'] for track in history}
            used.update(self.model.by_video[video]['key'] for video in excluded if video in self.model.by_video)
            ranked = {}
            for row in rows:
                group = row['mode_key']
                if (row['purpose'] == 'membership' and group not in local and group not in ranked
                        and not track_excluded(row, excluded) and row['key'] not in used
                        and self.model._allowed(row) and genres.allows(row)):
                    ranked[group] = row

        target = None
        for group in groups:
            check_cancellable_work()
            if ranked is None:
                target = next(iter(self.stream_pool(group, history, excluded, limit=1, genres=genres)), None)
            else:
                target = ranked.get(group)
            if target is not None:
                break
        if target is None:
            return None
        self.model._read_vectors([target['key']])

        if local.intersection(avoid_entries):
            paths = self._stream_paths(start, avoid_entries=avoid_entries)
        path = paths.get(group) or self._stream_crossing(start, group, paths, local)
        distance = STREAM_DESTINATION_DISTANCE
        pools = {}

        def pick(sequence, _anchor, feedback, blocked, current, position, reserved):
            step = len(sequence) - len(history) + 1
            # Include both sides of a crossing within the visible six songs.
            # The destination recording itself remains held out.
            index = min(len(path) - 1, 1 + step * len(path) // distance)
            group = path[index]
            blocked = blocked | {target['key']}
            waypoints = (*path[index:], *reversed(path[1:index]))
            if picker is not None:
                return picker(sequence, target, feedback, blocked, current, position, reserved,
                              preferred_group=group, waypoints=waypoints, recurring=recurring if step == 1 else None,
                              record_recurring=record_recurring and step == 1)
            # A thin waypoint may run out of spaced artists before the preview
            # is full. Keep the route and try the closest preceding waypoint.
            for group in waypoints:
                if group not in pools:
                    pools[group] = self.stream_pool(group, sequence, blocked, genres=genres)
                if position is not None:
                    waypoint = next(iter(pools[group]), current)
                    return self.model.next_track(sequence, target=waypoint, feedback=feedback, excluded=blocked,
                                           current=current, mix_position=position, reserved=reserved)
                track = self.next_in_pool(pools[group], sequence, target, feedback, blocked,
                    include_fresh=True, mix_position=position, require_spacing=True,
                    recurring=recurring if step == 1 else None, record_recurring=record_recurring and step == 1)
                if track is not None:
                    return track
            return None

        return pick

    def stream_pool(self, group, history, excluded, *, limit=32, spaced=False, genres=None):
        if group not in self.model.cluster_members:
            return []

        if spaced:
            self.model._artist_credits(history[-radio_rotation.ARTIST_GAP:])

        def prepare_page(reader, rows):
            self.model._page_axes(reader, rows)
            if spaced:
                # The prepared page is already in memory. Resolve credits before
                # filtering it so a deep scan can get past collaborator variants.
                self.model._artist_credits(rows)

        def allowed(track):
            return (self.model._allowed(track) and (genres is None or genres.allows(track))
                    and (not spaced or radio_rotation.artist_gap(track, history) > radio_rotation.ARTIST_GAP))

        tracks = self.model.prepared.tracks('radio', group, 'membership', allowed=allowed,
            excluded=excluded, used={t['key'] for t in history}, limit=limit, include_display=False,
            sample_membership=not spaced and self.model.cluster_members[group] > 32, prepare_page=prepare_page)
        for track in tracks:
            track['_radio_mode'] = group
            self.model.membership.setdefault(track['key'], group)
        self.model.retain(tracks)
        self.model._read_vectors([t['key'] for t in [*tracks, *history[-8:]]])
        return tracks

    def stream_picker(self, group, *, anchor=None):
        """Try the stream's group and its neighbours before relaxing artist spacing."""
        self.model.refresh_exclusions()
        groups = list(self.model.continuation_groups(group))
        pools = {}
        checked_live = False

        def pick(history, target, feedback, excluded):
            nonlocal checked_live
            index = 0
            while index < len(groups):
                nearby = groups[index]
                index += 1
                if nearby not in pools:
                    pools[nearby] = self.stream_pool(nearby, history, excluded)
                pool = pools[nearby]
                if index == 1 and not pool and not checked_live and anchor is not None:
                    checked_live = True
                    moved = self.model._live_group(anchor)
                    if moved and moved != group:
                        if moved in self.model.pools:
                            self.model.membership[anchor['key']] = moved
                            extras = [mid for mid in (moved, *self.model._neighbours(moved)) if mid not in groups]
                            groups[1:1] = extras
                        else:
                            live = self.model._live_group_pool(moved, history, excluded, limit=32)
                            track = self.next_in_pool(live, history, target, feedback, excluded,
                                                      include_fresh=True, require_spacing=True)
                            if track is not None:
                                return track
                track = self.next_in_pool(pool, history, target, feedback, excluded,
                                          include_fresh=True, require_spacing=True)
                if track is not None:
                    return track
                # The rotation sample can contain only one artist even when
                # there are other eligible artists farther down the same pool.
                if self.model.cluster_members.get(nearby, 0) > len(pool):
                    deeper = self.stream_pool(nearby, history, excluded, spaced=True)
                    if deeper:
                        pools[nearby] = list({t['key']: t for t in [*pool, *deeper]}.values())
                        track = self.next_in_pool(deeper, history, target, feedback, excluded,
                                                  require_spacing=True)
                        if track is not None:
                            return track
            return None

        return pick

    def tuned_heads(self, history, anchor, excluded, feedback, *, mix_position=None):
        """Share candidate facts, with an independent intensity draw per head."""
        if not self.model._tuning_read:
            return None
        self.model._page_axes(self.model.read_store, history[-8:])
        genres = GenrePolicy(self.model.tuning['theme'], history, axes=self.model.axes)
        context = self.model.cluster_for(anchor)
        if mix_position is not None or self.model.tuning['energy'] != radio_intensity.NEUTRAL:
            picker = radio_tuned.tuned_fill_picker(self.model, history, energy=True)
            if picker is None:
                # The caller's ordinary per-head planner also draws one band
                # per choice. Do not reuse a single narrowed pool for all heads.
                return None
            heads = []
            for _ in range(4):
                pick = picker(history, anchor if not heads else None, feedback, excluded,
                              history[-1] if history else None, mix_position, (), other_anchors=heads,
                              preferred_group=context if not heads else None)
                if pick is None:
                    break
                heads.append(pick)
                excluded = excluded | {pick['key']}
            radio_tuned.finish_tuned_fill(self.model, heads)
            return heads if len(heads) == 4 else None
        preference = None
        order = self.model._ordered_track_groups(context)
        if preference is not None or genres.pinned or genres.breadth == 1:
            pool = radio_tuned.tuned_group_shortlist(self.model, history, excluded, genres, order, preference)
            if pool is None:
                if not self.model.prepared.has_intensity:
                    return None
                pool = self.model._stored_intensity_candidates(history, excluded, genres, order, preference, heads=True)
        else:
            pool, groups = [], set()
            for group in dict.fromkeys([context, *order, *self.model.pools]):
                tracks = self.stream_pool(group, history, excluded, limit=16)
                if tracks:
                    groups.add(group)
                    pool.extend(tracks)
                if len(groups) == 4:
                    break
            wanted = radio_rotation.next_kind(history, self.model.tuning['comfort'])
            if wanted == 'new' and not any(track['_radio_rotation'] == wanted for track in pool):
                used = {track['key'] for track in [*history, *pool]}
                fresh = self.model._fresh_reserve(excluded, used, genres)
                self.model.retain(fresh)
                self.model._read_vectors([track['key'] for track in fresh])
                pool.extend(fresh)
        catalog = {track['key'] for track in pool if track.pop('_radio_catalog_only', False)}
        self.model._artist_credits([*pool, *history[-radio_rotation.ARTIST_GAP:]])
        heads, groups = [], set()
        for _ in range(4):
            tier = radio_intensity.narrow(pool, preference)
            tier = [track for track in tier if track['key'] not in catalog] or tier
            tier = radio_rotation.spaced(tier, history) or tier
            tier = radio_rotation.spaced(tier, heads) or tier
            distinct = [track for track in tier if self.model.cluster_for(track) not in groups]
            active = [track for track in distinct if self.model.cluster_for(track) == context] if not heads else []
            pick = self.next_in_pool(active or distinct or tier, history, anchor if not heads else None,
                                     feedback, excluded, other_anchors=heads, mix_position=mix_position)
            if pick is None:
                break
            heads.append(pick)
            groups.add(self.model.cluster_for(pick))
            excluded = excluded | {pick['key']}
            pool = [track for track in pool if track['key'] != pick['key']]
        return heads if len(heads) == 4 else None

    def alternative_pools(self, history, active, retained, count, excluded, depth, *, recurring=None):
        """Choose the groups for the menu before scoring any of its anchors."""
        context = self.model.cluster_for(history[0]) if len(history) == 1 else self.model._context(history)
        active_group = self.model.cluster_for(active)
        taken = [self.model.cluster_for(track) for track in retained]
        groups = [mid for mid in self.model.pools if mid in self.model.cluster_members and mid not in [active_group, *taken]]
        context_scores = self.model._recurring_group_scores(groups, recurring) if recurring else {}
        result, short = [], []
        while groups and len(result) < count:
            check_cancellable_work()

            def priority(group):
                overlap = max((self.model._group_affinity(old, group) for old in taken), default=0.)
                return self.model._track_group_priority(context, group, True) + .65 * overlap - context_scores.get(group, 0.)

            group = min(groups, key=priority)
            groups.remove(group)
            pool = self.stream_pool(group, [*history, active, *retained], excluded)
            if len(pool) >= depth:
                result.append(pool)
                taken.append(group)
            elif pool:
                short.append(pool)
        return (result + short)[:count]

    def next_in_pool(self, pool, history, target, feedback, excluded, *, other_anchors=(), include_fresh=False,
                     mix_position=None, recurring=None, record_recurring=False, require_spacing=False):
        keys = {t['key'] for t in history}
        keys.update(self.model.by_video[video]['key'] for video in excluded if video in self.model.by_video)
        eligible = [track for track in pool if not track_excluded(track, excluded) and track['key'] not in keys]
        genres = GenrePolicy(self.model.tuning['theme'], history, axes=self.model.axes)
        if include_fresh and self.model.group_head and pool and radio_rotation.next_kind(history, self.model.tuning['comfort']) == 'new':
            # Admit discoveries in the stream's track group or sharing its exact
            # genre, then use the normal choice tier.
            reference = pool[0]
            group, genre_key = self.model.cluster_for(reference), genres.key(reference)
            fresh = self.model._fresh_reserve(excluded, keys | {track['key'] for track in eligible}, genres)
            self.model.retain(fresh)
            self.model._read_vectors([track['key'] for track in fresh])
            eligible.extend(track for track in fresh
                            if self.model.cluster_for(track) == group or (genre_key and genres.key(track) == genre_key))
        if require_spacing:
            # Prepared candidates have credits; playback history may still be a
            # saved session without them. Compare the same identity form on both.
            self.model._artist_credits([*eligible, *history[-radio_rotation.ARTIST_GAP:]])
            eligible = radio_rotation.spaced(eligible, history)
        preference = radio_intensity.preference(self.model.tuning['energy'], mix_position, history[-1] if history else None,
                                                 rng=self.model.rng)
        return radio_ranking.choose(self.model, eligible, history, target, feedback, genres, other_anchors=other_anchors,
                            sequence=target is not None, prefetched=True, preference=preference,
                            recurring=recurring, record_recurring=record_recurring)
