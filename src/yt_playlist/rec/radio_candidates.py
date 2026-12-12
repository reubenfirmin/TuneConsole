"""Rank bounded lookahead, replenished through the listener's musical groups.

The recommendation worker owns group discovery, taste scoring and prepared pools.
Track vectors are fetched by key for selected candidates without rebuilding
any model. The current-listening layer is sampled by a background worker and
cached; playback picks and status polls never load the library embedding matrix.
"""
from contextlib import nullcontext
from collections import defaultdict
from copy import copy, deepcopy
import logging
import math
import random

import numpy as np

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.util.version_policy import VersionSelection
from yt_playlist.core.work_diagnostics import work_span
from yt_playlist.rec import (embedding_vectors as vectors, group_learning, musical_character, rec_params,
                             radio_catalog, radio_intensity, radio_ranking, radio_rotation, radio_tuning, scoring,
                             vector_math)
from yt_playlist.rec.radio_candidate_inputs import prepared_inputs
from yt_playlist.rec.radio_genres import GenrePolicy
from yt_playlist.rec.radio_identity import excluded as track_excluded
from yt_playlist.rec.radio_startup import allowed_seed, recurring_context, replayed_seed_keys, seed_artist, startup_shortlist
from yt_playlist.rec.stored_radio import initial_pool as _initial_pool, LOOKAHEAD as CLUSTER_POOL_LIMIT
from yt_playlist.repos import live_group_queries
from yt_playlist.util import genre_map

NEIGHBOUR_COUNT = 4
GENRE_POOL_LIMIT = 4
GAP_EXPLORATION_INTERVAL = 12
STREAM_DESTINATION_DISTANCE = 12
logger = logging.getLogger(__name__)


def _bounded_track_groups(groups, current):
    """Keep the preferred order with room for the current group as a fallback."""
    bounded = groups[:GENRE_POOL_LIMIT]
    if current not in bounded and current in groups:
        bounded[-1] = current
    return bounded


_unit = vector_math.unit
_cosine = vector_math.cosine


class RadioCandidates:
    @work_span("radio: load prepared track group pools")
    def __init__(self, store, now, tuning=None, *, now_source=None, initial_queue=False):
        self.store = store
        self.prepared_at = now
        self.tuning = radio_tuning.controls(tuning or radio_tuning.DEFAULTS)
        self.now_posterior, self.now_gain, self.now_sampled_at, self.group_allocation = {}, 0., now, {}
        self.rng = random.Random()
        self.tracks, self.index, self.by_video = [], {}, {}
        self.by_key, self.membership, self.pools, self.prior = {}, {}, {}, {}
        self._credit_cache = {}
        self.loaded, self.vectors, self.vector_reads, self.affinities = set(), {}, set(), {}
        self.catalog_pools = {}
        self.intensity_pools = {}
        self.rotated = set()
        from yt_playlist.controllers.radio_inputs import inputs_for
        self.inputs = inputs_for(store)
        self.eligibility_at = now
        self.axes = {}
        self._scoped_axes = initial_queue
        self._tuning_read = False

        def capture(reader):
            if not self._scoped_axes:
                self.axes = self.inputs.taxonomy_facts(reader)
            self.maximum_length = 60 * rec_params.setting_param(reader.settings, 'max_track_minutes')
            self.blocked, self.muted = self.inputs.exclusions(reader, now)
            self.genre_weights = reader.rec_model.get_weights(now=now)
            return self.blocked, self.muted
        from yt_playlist.rec.stored_radio import PreparedRadio
        self.prepared = PreparedRadio(store, now)
        # Read one generation of the existing model, not its full vector pools.
        self.generation, self.encoding_model, _, self.modes, bundles = prepared_inputs(
            store, prepared=self.prepared, comfort=self.tuning['comfort'], capture=capture)
        self.group_head = bundles.get('_group_head')
        self.choice_context = {}
        if self.prepared.generation is not None:
            self.choice_context['recommendation_generations'] = [self.prepared.generation]
        catalog = bundles.get('_radio') or {}
        self.cluster_members = {version: members for version, members in (catalog.get('members') or {}).items()
                                if members}
        self.catalog_scores = catalog.get('scores') or {}
        intensity = catalog.get('intensity') or {}
        self.intensity_index = intensity.get('clusters', {}) if (
            self.cluster_members and intensity.get('version') == radio_intensity.VERSION
            and intensity.get('profile_version') == musical_character.VERSION) else {}
        self.lazy_modes = bundles.get('_lazy_modes', set())
        if initial_queue and self.lazy_modes:
            self.apply_now(self.sample_now(now, prepared=True))
        elif not initial_queue and (now_source is None or self.group_head):
            self.refresh_now(now)
        else:
            self.now_sampled_at = 0
        retained = []
        for mid in self.modes:
            if mid in self.lazy_modes:
                self.pools[mid] = []
                continue
            if self.lazy_modes:
                continue
            bucket = bundles.get(mid, {})
            pool = (bucket['_radio_pool'] if '_radio_pool' in bucket else
                    _initial_pool(bucket, mid, self.blocked, self.muted, self.tuning['comfort']))
            if pool or self.cluster_members.get(mid):
                self.pools[mid] = pool
                retained.extend(pool)
                self.membership.update({t["key"]: mid for t in pool})
                # Personal taste and collaborative rankings were already computed.
                ppr = self.prepared.positions(mid, [t['key'] for t in pool])
                self._set_prior(mid, pool, ppr)
        self.retain(retained)
        self.modes = {mid: m for mid, m in self.modes.items() if mid in self.pools}
        self.centroids = {mid: _unit(m['centroid']) for mid, m in self.modes.items() if 'centroid' in m}
        if self.group_head and self.modes:
            self.choice_context['musical_groups'] = [
                {key: group[key] for key in ('group_id', 'name')} for group in self.modes.values()]
        self._neighbour_graph()
        self.shared_fresh = (None if self.lazy_modes else
            bundles.get('all', {}).get('fresh', []) if self.group_head and self.pools else [])
        if not self.pools:
            # Cold start stays bounded, without another scoring pass or size gate.
            rows = bundles.get("all", {}).get("wheelhouse", [])[:CLUSTER_POOL_LIMIT]
            if not rows:
                rows = radio_catalog.fallback_pool(store, self._allowed, limit=CLUSTER_POOL_LIMIT)
            fresh = bundles.get("all", {}).get("fresh", [])
            if self._scoped_axes:
                with self.inputs.read_view() as reader:
                    self._page_axes(reader, [*rows, *fresh])
            fresh = [{**t, "_radio_fresh": True} for t in fresh if self._allowed(t)]
            quota = round(CLUSTER_POOL_LIMIT * .85 * (1 - self.tuning["comfort"]))
            combined = fresh[:quota] + rows + fresh[quota:]
            unique = {}
            for track in combined:
                if self._allowed(track):
                    unique.setdefault(track["key"], {**track, "_radio_mode": "local"})
            pool = list(unique.values())[:CLUSTER_POOL_LIMIT]
            self.pools["local"] = pool
            self.prior["local"] = {t["key"]: 1 - i / max(1, len(pool)) for i, t in enumerate(pool)}
            self.membership.update({t["key"]: "local" for t in pool})
            self.retain(pool)
            self.neighbours["local"] = []

    def for_tuning(self, values):
        if not hasattr(self.prepared, 'for_tuning'):
            return None
        plan = copy(self)
        plan.configure(values)
        plan.prepared = self.prepared.for_tuning(plan.tuning['comfort'])
        plan.rng = random.Random()
        plan.rng.setstate(self.rng.getstate())
        plan.by_key, plan.by_video = dict(self.by_key), dict(self.by_video)
        plan.membership, plan.neighbours = dict(self.membership), dict(self.neighbours)
        plan.vectors, plan.vector_reads = dict(self.vectors), set(self.vector_reads)
        plan.affinities = dict(self.affinities)
        plan.tracks, plan.index = list(self.tracks), dict(self.index)
        plan.loaded, plan.rotated = set(), set()
        plan.catalog_pools, plan.intensity_pools = {}, {}
        plan.pools = {mode: [] if mode in self.lazy_modes else deepcopy(pool)
                      for mode, pool in self.pools.items()}
        plan.prior = {mode: scores for mode, scores in self.prior.items() if mode not in self.lazy_modes}
        plan._tuning_read = bool(self.lazy_modes and self.cluster_members)
        plan._scoped_axes = plan._tuning_read or self._scoped_axes
        plan.axes = {} if plan._tuning_read else dict(self.axes)
        return plan

    def tuning_inputs(self, tracks, now):
        """Refresh mutable rules inside the menu's planning snapshot."""
        self.refresh_exclusions(now)
        self.maximum_length = self.prepared.planning_fact('radio-maximum-duration',
            lambda: 60 * rec_params.setting_param(self.read_store.settings, 'max_track_minutes'))
        self.genre_weights = self.prepared.planning_fact('radio-genre-weights',
            lambda: self.read_store.rec_model.get_weights(now=now))
        self._page_axes(self.read_store, tracks)

    def close(self):
        self.prepared.close()

    def _set_prior(self, mode, pool, ppr):
        self.prior[mode] = {track['key']: .7 * (1 - index / len(pool)) +
                            (.3 / (1 + ppr[track['key']]) if track['key'] in ppr else 0)
                            for index, track in enumerate(pool)}

    def _initial_track_group_pool(self, mode):
        if mode in self.lazy_modes and mode not in self.prior:
            with self.prepared.planning_read():
                if self._tuning_read and mode in self.cluster_members:
                    pool = self.prepared.tracks('radio', mode, 'membership', allowed=self._allowed,
                                                include_display=False, prepare_page=self._page_axes)
                    ppr = {}
                else:
                    pool = self.prepared.initial_track_group_pool(mode, self.blocked, self.muted, self.tuning['comfort'])
                    ppr = self.prepared.positions(mode, [track['key'] for track in pool])
                self.retain(pool)
            for track in pool:
                self.membership.setdefault(track['key'], mode)
            self.pools[mode] = pool
            self._set_prior(mode, pool, ppr)
        return self.pools.get(mode, [])

    @property
    def read_store(self):
        """Use the current planning snapshot without replacing the live owner."""
        prepared = getattr(self, 'prepared', None)
        return prepared.current_reader if prepared is not None and prepared.current_reader is not None else self.store

    def _cluster_pool(self, mid, history, excluded, *, genres=None):
        """Keep a bounded live lookahead without imposing a session-length cap."""
        self.refresh_exclusions()
        pool = self._load(mid)
        used = {t['key'] for t in history}
        used.update(self.by_video[v]['key'] for v in excluded if v in self.by_video)
        eligible = [t for t in pool if not track_excluded(t, excluded)
                    and t['key'] not in used and self._allowed(t)
                    and (genres is None or genres.allows(t))]
        self._rotation_facts([*eligible, *history[-radio_rotation.WINDOW:]])
        wanted = radio_rotation.next_kind(history, self.tuning['comfort'])
        missing = not any(track['_radio_rotation'] == wanted for track in eligible)
        if self.group_head and self.tuning['energy'] == .5 and (wanted == 'new' and missing or not eligible):
            known = {track['key'] for track in eligible}
            fresh_candidates = [track for track in self._fresh_reserve(excluded, used, genres)
                                if track['key'] not in known]
            if fresh_candidates and self.centroids:
                self._read_vectors([track['key'] for track in fresh_candidates
                                    if track['key'] not in self.membership])
            fresh = [{**track, '_radio_mode': mid} for track in fresh_candidates
                     if self.cluster_for(track) == mid]
            if fresh:
                self.retain(fresh)
                eligible = radio_rotation.reserve([*eligible, *fresh], CLUSTER_POOL_LIMIT, self.tuning['comfort'])
                missing = not any(track['_radio_rotation'] == wanted for track in eligible)
        if mid not in self.cluster_members or (
                mid in self.rotated and not missing and len(eligible) >= max(24, len(pool) * .75)):
            return eligible
        # Keep a taste-ranked reserve, and sample another bounded window of the
        # same prepared track group. A new session must reach beyond the Home head
        # even when that head alone could supply all four short branches.
        if mid not in self.rotated or missing:
            eligible = radio_rotation.reserve(eligible, CLUSTER_POOL_LIMIT // 2, self.tuning['comfort'])
            self.rotated.add(mid)
        rejected = used | self.blocked | {t['key'] for t in eligible}
        allowed = lambda t: self._allowed(t) and (genres is None or genres.allows(t))
        added = self.prepared.tracks('radio', mid, 'membership', excluded=excluded, used=rejected,
                                    allowed=allowed, limit=CLUSTER_POOL_LIMIT - len(eligible))
        for track in added:
            track['_radio_mode'] = mid
            self.membership[track['key']] = mid
        self.retain(added)
        self._read_vectors([t['key'] for t in added])
        self._energy(added)
        self.pools[mid] = [*eligible, *added]
        return self.pools[mid]

    def _fresh_reserve(self, excluded, used, genres):
        """Supplement owned leaves with ranked, currently eligible discoveries."""
        allowed = lambda track: self._allowed(track) and (genres is None or genres.allows(track))
        if self.shared_fresh is None:
            self.shared_fresh = self.prepared.tracks(self.prepared.fresh_surface, 'all', 'fresh',
                                                     allowed=self._allowed)
        tracks = [dict(track) for track in self.shared_fresh if track['key'] not in used
                  and not track_excluded(track, excluded) and allowed(track)]
        self._rotation_facts(tracks)
        tracks = [track for track in tracks if track['_radio_rotation'] == 'new']
        if len(tracks) < CLUSTER_POOL_LIMIT // 2:
            used = used | {track['key'] for track in tracks}
            genre = genres.key(genres.current) if genres and genres.pinned else None

            def load():
                return self.prepared.tracks(self.prepared.fresh_surface, 'all', 'fresh',
                    excluded=excluded, used=used, allowed=allowed, limit=CLUSTER_POOL_LIMIT - len(tracks),
                    unheard_discoveries=True)

            key = ('fresh-reserve', genre, frozenset(excluded), frozenset(used))
            tracks += self.prepared.planning_fact(key, load)
        return [{**track, '_radio_fresh': True, '_radio_catalog_score': 1 - i / CLUSTER_POOL_LIMIT}
                for i, track in enumerate(tracks)]

    def _rotation_group_tracks(self, eligible, history, order, *, prefetched=False):
        """Prefer tracks from a nearby group supplying the due category within the same fit tier."""
        if not prefetched:
            self._rotation_facts([*eligible, *history[-radio_rotation.WINDOW:]])
        wanted = radio_rotation.next_kind(history, self.tuning['comfort'])
        source = [track for track in eligible if track['_radio_rotation'] == wanted] or eligible
        mid = min((self.cluster_for(track) for track in source), key=order.index)
        return [track for track in eligible if self.cluster_for(track) == mid]

    def _ordered_track_groups(self, current):
        """Themed starts inside its current leaf; its genre pin governs fallback."""
        others = [mid for mid in self.pools if mid != current]
        nearby = self.tuning['theme'] >= .5
        others.sort(key=lambda mid: self._track_group_priority(current, mid, nearby))
        if self.tuning['theme'] == 1:
            return [current, *others]
        if self.tuning['theme'] > 0:
            others = others[:NEIGHBOUR_COUNT]
            # Intermediate settings progressively change the chance of leaving
            # the current region, rather than exhausting it at every dial value.
            return ([current, *others] if self.rng.random() < self.tuning['theme']
                    else [*others, current])
        return [*others, current]

    def _intensity_group_order(self, current, genres, excluded):
        if self._tuning_read and self.prepared.has_intensity:
            return self._ordered_track_groups(current)
        if (genres.breadth == 1 and self.group_head
                or not self.cluster_members and (genres.pinned or genres.breadth == 1)):
            return self._genre_modes(genres, excluded)
        return self._ordered_track_groups(current)

    def _intensity_candidates(self, history, excluded, genres, group_order, preference, *, reserved=()):
        """Compare prepared fit across track groups before hydrating at most four pools."""
        if (self.cluster_members and preference.share < radio_intensity.NEUTRAL
                and callable(getattr(self.prepared, 'tuning_ranks', None))):
            # Persisted max(Energize,Release) headings cannot bound Relax or
            # confidence. Rank the current light SQL rows before hydrating the
            # shortlist, just as the shared live fill does.
            with self.prepared.planning_read():
                self.refresh_exclusions()
                rows = self._tuned_group_shortlist(history, excluded, genres, group_order, preference)
                if rows is not None:
                    used = {track['key'] for track in history} | self.blocked
                    return self._selection_tier(rows, history, excluded, genres, used,
                                                group_order, preference, reserved)
        if self.prepared.has_intensity:
            with self.prepared.planning_read():
                return self._stored_intensity_candidates(history, excluded, genres, group_order, preference,
                                                         reserved=reserved)
        self.refresh_exclusions()
        self.genre_weights = self.read_store.rec_model.get_weights(now=max(self.prepared_at, self.now_sampled_at))
        used = {t['key'] for t in history} | self.blocked
        used.update(self.by_video[v]['key'] for v in excluded if v in self.by_video)
        order = list(dict.fromkeys([*group_order, *self.pools]))
        if self._scoped_axes and self._has_genre_exclusions():
            labels = [{'genre': label} for mid in order for bands in (self.intensity_index.get(mid),) if bands
                      for _, group_labels in radio_intensity.ordered_bands(bands, preference)
                      for label in group_labels]
            if labels:
                reader = self.read_store
                with (self.inputs.read_view() if reader is self.store else nullcontext(reader)) as reader:
                    self._page_axes(reader, labels)
        options = []
        for rank, mid in enumerate(order):
            bands = self.intensity_index.get(mid)
            if bands:
                for priority, labels in radio_intensity.ordered_bands(bands, preference):
                    if any(self._genre_allowed(label) and genres.allows({'genre': label})
                           and any(key not in used for key in keys) for label, keys in labels.items()):
                        options.append((priority, rank, mid))
                        break
            else:
                rows = [t for t in self._initial_track_group_pool(mid)
                        if t['key'] not in used and not track_excluded(t, excluded) and self._allowed(t) and genres.allows(t)]
                if rows:
                    priority = min(radio_intensity.track_priority(t, preference) for t in rows)
                    options.append((priority, rank, mid))
                elif self.cluster_members.get(mid):
                    options.append((radio_intensity.priority(radio_intensity.NEUTRAL, preference),
                                    rank, mid))
        eligible = []
        for _, _, mid in sorted(options)[:GENRE_POOL_LIMIT]:
            bands = self.intensity_index.get(mid)
            if bands:
                token = (mid, preference)
                pool = [t for t in self.intensity_pools.get(token, []) if t['key'] not in used
                        and not track_excluded(t, excluded) and self._allowed(t) and genres.allows(t)]
                if len(pool) < 24:
                    keys = (key for _, labels in radio_intensity.ordered_bands(bands, preference)
                            for label, members in labels.items() if self._genre_allowed(label)
                            and genres.allows({'genre': label}) for key in members)
                    pool = radio_catalog.cluster_pool(self.read_store, keys, excluded, used,
                        lambda t: self._allowed(t) and genres.allows(t), limit=CLUSTER_POOL_LIMIT)
                    for track in pool:
                        track['_radio_mode'] = mid
                        self.membership[track['key']] = mid
                    self.retain(pool)
                    self._read_vectors([t['key'] for t in pool])
                    self._cache_intensity_pool(token, pool)
            else:
                pool = (self._cluster_pool(mid, history, excluded, genres=genres)
                        if self.cluster_members else self._load(mid))
            eligible += [t for t in pool if not track_excluded(t, excluded) and t['key'] not in used
                         and self._allowed(t) and genres.allows(t)]
        return self._selection_tier(eligible, history, excluded, genres, used, order, preference, reserved)

    def _stored_intensity_candidates(self, history, excluded, genres, group_order, preference, *, heads=False, reserved=()):
        def eligibility():
            self.refresh_exclusions()
            return self.read_store.rec_model.get_weights(now=max(self.prepared_at, self.now_sampled_at))
        self.genre_weights = self.prepared.planning_fact('radio-genre-weights', eligibility)
        used = {t['key'] for t in history} | self.blocked
        used.update(self.by_video[video]['key'] for video in excluded if video in self.by_video)
        order = list(dict.fromkeys([*group_order, *self.pools]))
        if self._tuning_read and (genres.pinned or genres.breadth or genres.focus or self._has_genre_exclusions()):
            headings = self.prepared.intensity_headings()
            self._page_axes(self.read_store, ({'genre': label} for bands in headings.values()
                                             for labels in bands.values() for label in labels))
        allowed = lambda track: self._allowed(track) and genres.allows(track)
        genre_matches = {}

        def genre_allowed(label):
            if label not in genre_matches:
                genre_matches[label] = self._genre_allowed(label) and genres.allows({'genre': label})
            return genre_matches[label]

        criteria = dict(allowed=allowed, genre_allowed=genre_allowed, excluded=excluded, used=used)
        eclectic = self.group_head and genres.breadth == 1
        options = radio_intensity.rank_prepared_track_groups(
            self.prepared, order, preference, criteria, limit=GENRE_POOL_LIMIT, eclectic=eclectic,
            contrast=genres.contrast if genres.recent else None)
        eligible = []
        for _, _, mid, witness in options:
            if not self._tuning_read:
                self._initial_track_group_pool(mid)
            token = (mid, preference)
            pool = [track for track in self.intensity_pools.get(token, []) if track['key'] not in used
                    and not track_excluded(track, excluded) and allowed(track)]
            if len(pool) < 24:
                _, pool = self.prepared.intensity_pool(mid, preference, **criteria,
                                                      limit=16 if heads else CLUSTER_POOL_LIMIT)
                if not pool:
                    pool = self.prepared.tracks('radio', mid, 'membership', allowed=allowed, excluded=excluded,
                                                used=used, include_display=False, prepare_page=self._page_axes,
                                                limit=16 if heads else CLUSTER_POOL_LIMIT)
                for track in pool:
                    track['_radio_mode'] = mid
                    self.membership[track['key']] = mid
                self.retain(pool)
                self._read_vectors([track['key'] for track in pool])
                self._cache_intensity_pool(token, pool)
            if eclectic:
                # A rotating lookahead can miss the recording used to admit this leaf.
                witness['_radio_mode'] = mid
                self.membership[witness['key']] = mid
                self.retain([witness])
                pool = [witness, *(track for track in pool if track['key'] != witness['key'])][:CLUSTER_POOL_LIMIT]
            eligible.extend(pool)
        if heads:
            wanted = radio_rotation.next_kind(history, self.tuning['comfort'])
            if wanted == 'new' and not any(track['_radio_rotation'] == wanted for track in eligible):
                fresh = self._fresh_reserve(excluded, used | {track['key'] for track in eligible}, genres)
                self.retain(fresh)
                self._read_vectors([track['key'] for track in fresh])
                eligible.extend(fresh)
            return eligible
        return self._selection_tier(eligible, history, excluded, genres, used, order, preference, reserved)

    def _cache_intensity_pool(self, token, pool):
        # A softer slot depends on its preceding song. Retain only the current
        # shortlists, rather than one full pool for every song heard all day.
        self.intensity_pools[token] = pool
        while len(self.intensity_pools) > GENRE_POOL_LIMIT * 2:
            self.intensity_pools.pop(next(iter(self.intensity_pools)))

    def _selection_tier(self, eligible, history, excluded, genres, used, order, preference, reserved):
        wanted = radio_rotation.next_kind(history, self.tuning['comfort'])
        if self.group_head and (wanted == 'new' or not eligible):
            fresh = self._fresh_reserve(excluded, used | {track['key'] for track in eligible}, genres)
            self.retain(fresh)
            eligible.extend(fresh)
        eligible = radio_intensity.narrow(eligible, preference)
        if reserved:
            eligible = [track for track in eligible if not track_excluded(track, reserved)] or eligible
        # Eclectic compares contrast across groups in the selected energy tier.
        if self.cluster_members and eligible and not (self.group_head and genres.breadth == 1):
            return self._rotation_group_tracks(eligible, history, order)
        return eligible

    def refresh_now(self, now):
        """Called by preparation/maintenance workers, never by a playback pick or status."""
        self.apply_now(self.sample_now(now))

    def sample_now(self, now, *, store=None, prepared=False):
        """Calculate privately; active sessions publish under their operation lock."""
        store = store or self.store
        try:
            if self.group_head:
                if prepared:
                    from yt_playlist.library import mix_listening

                    prior = mix_listening.group_prior(store, self.group_head, now)
                    recent = mix_listening.recent_group_leans(store, now)
                else:
                    prior = scoring.group_prior(store, self.group_head, now)
                    recent = None
                posterior, gain = prior
                allocation = group_learning.current_allocation(store, self.group_head, now, prior=prior, recent=recent)
                return ({version: posterior[group['group_id']] for version, group in self.modes.items()
                         if group['group_id'] in posterior and gain},
                        gain if posterior else 0., now, {version: allocation.get(group['group_id'], 0.)
                                    for version, group in self.modes.items()})
            posterior, gain = scoring.mode_prior(store, now) if self.modes else (None, 0.)
            from yt_playlist.core.radio_checkpoint import encoder_digest
            if encoder_digest(store.rec_model.recording_encoder()) != encoder_digest(self.encoding_model):
                posterior = None
            return ({str(mid): share for mid, share in (posterior or {}).items()
                     if str(mid) in self.modes}, gain, now, {})
        except Exception:
            logger.debug("Radio current-listening sample deferred", exc_info=True)
            return {}, 0., now, {}

    def apply_now(self, sample):
        self.now_posterior, self.now_gain, self.now_sampled_at, self.group_allocation = sample
        if hasattr(self, 'neighbours'):
            self._neighbour_graph()

    def _neighbour_graph(self):
        self.neighbours = {}
        # Current sparse crossings are loaded on demand for active regions.

    def _neighbours(self, mode):
        if mode not in self.neighbours:
            with self.prepared.planning_read():
                connected = list(self._group_connections(mode))
                connected.sort(key=lambda other: self._track_group_priority(mode, other, True))
                # A temporarily disconnected group still needs a playable
                # continuation while enrichment and grooming add crossings.
                if len(connected) < NEIGHBOUR_COUNT:
                    fallback = sorted((other for other in self.modes if other != mode and other not in connected),
                                      key=lambda other: self._track_group_priority(mode, other, True))
                    connected.extend(fallback[:NEIGHBOUR_COUNT - len(connected)])
                self.neighbours[mode] = connected[:NEIGHBOUR_COUNT]
        return self.neighbours[mode]

    def _group_connections(self, mode):
        """Read only this region on the same snapshot as its current ranked tracks."""
        group = self.modes.get(mode)
        if group is None or group.get('id') is None:
            return {}

        def read():
            with self.prepared._reader() as reader:
                keys = {item['id']: key for key, item in self.modes.items() if 'id' in item}
                return {keys[other]: score * support for other, score, support in
                        live_group_queries.adjacent_groups(reader.conn, group['id']) if other in keys}

        return self.prepared.planning_fact(('group-connections', mode), read)

    def _group_affinity(self, current, other):
        return self._group_connections(current).get(other, 0.)

    def _read_frontier(self, modes):
        """Share one scoped query across groups needed for route planning."""
        groups = {mode: self.modes[mode]['id'] for mode in modes
                  if mode not in self.neighbours and self.modes.get(mode, {}).get('id') is not None}
        if not groups:
            return
        with self.prepared._reader() as reader:
            adjacent = live_group_queries.adjacency_map(reader.conn, from_groups=groups.values())
        keys = {item['id']: key for key, item in self.modes.items() if 'id' in item}
        for mode, identity in groups.items():
            connections = {keys[other]: score * support for other, score, support in adjacent.get(identity, ())
                           if other in keys}
            self.prepared.planning_fact(('group-connections', mode), lambda connections=connections: connections)

    def _track_group_priority(self, current, other, nearby):
        affinity = self._group_affinity(current, other)
        return -self._now(other, affinity if nearby else -affinity) - .2 * self.group_allocation.get(other, 0.)

    def configure(self, values):
        self.tuning = radio_tuning.controls(values)

    def refresh_exclusions(self, now=None):
        """Use the live feedback clock even when prepared/current-layer data is older."""
        self.eligibility_at = max(self.eligibility_at, self.prepared_at, self.now_sampled_at,
                                  now if now is not None else self.eligibility_at)
        # Prepared planning holds a pinned view; otherwise acquire one reader
        # for both exclusions so feedback updates cannot split the two facts.
        if getattr(getattr(self, 'prepared', None), 'current_reader', None) is not None:
            self.blocked, self.muted = self.prepared.planning_fact('radio-exclusions',
                lambda: self.inputs.exclusions(self.read_store, self.eligibility_at))
        else:
            with self.inputs.read_view() as reader:
                self.blocked, self.muted = self.inputs.exclusions(reader, self.eligibility_at)

    def _now(self, mid, base=0.):
        return radio_tuning.now_bonus(base, self.now_posterior.get(str(mid), 0), self.now_gain)

    def _allowed(self, track):
        return allowed_seed(track, self.blocked, self.muted, self.maximum_length, self._genre_allowed)

    def _genre_allowed(self, label):
        if self._scoped_axes and not self._has_genre_exclusions():
            return True
        if label and label not in self.axes and self._scoped_axes:
            reader = self.read_store
            with (self.inputs.read_view() if reader is self.store else nullcontext(reader)) as reader:
                self._page_axes(reader, ({'genre': label},))
        family, subgenre = self.axes.get(label, ('', None))
        return (self.genre_weights.get(f'genre:{family}', 1) != 0
                and self.genre_weights.get(f'genre:{subgenre}', 1) != 0)

    def _has_genre_exclusions(self):
        return self.prepared.planning_fact('radio-genre-exclusions',
            lambda: any(key.startswith('genre:') and weight == 0 for key, weight in self.genre_weights.items()))

    def _load_taxonomy(self):
        if self._scoped_axes and not self._tuning_read:
            reader = self.read_store
            self.axes.update(self.inputs.taxonomy() if reader is self.store else self.inputs.taxonomy_facts(reader))
            self._scoped_axes = False

    def _page_axes(self, reader, tracks):
        if self._scoped_axes:
            labels = {track.get('genre') for track in tracks} - self.axes.keys() - {None, ''}
            if labels:
                found = reader.genres.feature_axes(labels)
                self.axes.update({label: found.get(label, (None, None)) for label in labels})
                for family, key in found.values():
                    if key:
                        self.axes.setdefault(key, (family, key))

    def retain(self, tracks, *, rotation_loaded=False):
        """Retain session metadata when historical songs leave the prepared pool."""
        tracks = list(tracks)
        self._artist_credits(tracks)
        labels = {track.get('genre') for track in tracks} - self.axes.keys() - {None, ''}
        if labels:
            reader = self.read_store
            with (self.inputs.read_view() if reader is self.store else nullcontext(reader)) as reader:
                if self._scoped_axes:
                    self._page_axes(reader, tracks)
                else:
                    self.axes.update(self.inputs.taxonomy_facts(reader, labels))
        if not rotation_loaded:
            self._rotation_facts(tracks)
        if self.prepared.generation is not None:
            score_tracks = ([track for track in tracks if '_radio_catalog_score' not in track]
                            if self._tuning_read else tracks)
            scores = self.prepared.track_facts('scores', [track['key'] for track in score_tracks],
                lambda keys: self.read_store.recommendations.ranks('radio', 'all', 'scores', keys,
                                                                  generation=self.prepared.generation))
            for track in score_tracks:
                score = scores.get(track['key'], {}).get('score')
                if not track.get('_radio_fresh') or '_radio_catalog_score' not in track:
                    track['_radio_catalog_score'] = score or 0
        # Legacy saved sessions have no profile stamp. Hydrate those bounded
        # metadata records, while preserving profiles on already issued choices.
        self._energy([track for track in tracks if 'musical' not in track])
        for track in tracks:
            self.by_key.setdefault(track["key"], track)
            if video := track.get('video_id'):
                self.by_video.setdefault(video, track)

    def _artist_credits(self, tracks, *, refresh=False):
        """Resolve each performer's stable identity before applying the Radio gap."""
        missing = {track['key'] for track in tracks if refresh or track['key'] not in self._credit_cache}
        reader = self.read_store
        if missing:
            identities = reader.artists.track_keys(keys=sorted(missing))
            self._credit_cache.update({key: sorted(identities.get(key, ())) for key in missing})
        changed = False
        for track in tracks:
            artists = self._credit_cache[track['key']]
            changed |= track.get('artist_ids') != artists
            track['artist_ids'] = artists
        return changed

    def _read_vectors(self, keys):
        keys = list(dict.fromkeys(k for k in keys if k not in self.vector_reads))
        if not keys:
            return
        self.vector_reads.update(keys)
        # Incremental placements retain these coordinates. Only a model refit changes them.
        store = self.read_store
        with store._lock:
            from yt_playlist.core.radio_checkpoint import encoder_digest
            if encoder_digest(store.rec_model.recording_encoder()) != encoder_digest(self.encoding_model):
                return
            pools = store.rec_model.content_vector_pools(keys)
            for key, blob in {**pools['library'], **pools['discovered']}.items():
                vector = np.frombuffer(blob, dtype=np.float32)
                if not self.centroids or len(vector) == len(next(iter(self.centroids.values()))):
                    self.vectors[key] = _unit(vector)

    def _load(self, mid):
        if mid in self.loaded:
            return self.pools[mid]
        pool = self._initial_track_group_pool(mid)
        keys = [t["key"] for t in pool]
        store = self.read_store
        details = store.radio_catalog.recording_details(keys)
        valid = []
        for old in pool:
            key = old["key"]
            if key not in details:
                continue
            track = {**old, **details[key]}
            if not self._allowed(track):
                continue
            self.by_key[key] = track
            if video := track.get('video_id'):
                self.by_video[video] = track
            if key not in self.index:
                self.index[key] = len(self.tracks)
                self.tracks.append(track)
            valid.append(track)
        self._artist_credits(valid)
        self.pools[mid] = valid
        self.loaded.add(mid)
        self._energy(valid)
        self._read_vectors([t["key"] for t in valid])
        return valid

    def _energy(self, tracks):
        keys = [track['key'] for track in tracks]
        load = lambda keys: musical_character.load(self.read_store, keys)
        profiles = self.prepared.track_facts('profiles', keys, load)
        changed = False
        for track in tracks:
            profile = profiles.get(track['key'])
            if 'musical' in track and track['musical'] == profile:
                continue
            changed |= track.get('musical') != profile
            # Overlapping mode pools share reads, while each choice keeps its
            # own mutable metadata just as separate hydration passes did.
            track['musical'] = deepcopy(profile)
        return changed

    def refresh_metadata(self, tracks):
        """Refresh the visible recordings after enrichment or source changes."""
        keys = list(dict.fromkeys(t["key"] for t in tracks))
        if not keys:
            return False
        details = self.store.radio_catalog.recording_details(keys)
        self.axes = self.inputs.taxonomy(track.get('genre') for track in details.values())
        changed = self._rotation_facts(tracks)
        for track in tracks:
            values = details.get(track["key"])
            if values and any(track.get(k) != v for k, v in values.items()):
                track.update(values)
                self.by_key[track["key"]] = track
                if video := track.get('video_id'):
                    self.by_video[video] = track
                changed = True
        changed |= self._artist_credits(tracks, refresh=True)
        changed |= self._energy(tracks)
        if changed:
            self.affinities.clear()
        return changed

    def _rotation_facts(self, tracks):
        keys = list(dict.fromkeys(track['key'] for track in tracks))
        if not keys:
            return False
        load = lambda keys: self.read_store.radio_catalog.rotation_facts(keys)
        facts = self.prepared.track_facts('rotation', keys, load)
        changed = False
        for track in tracks:
            fact = facts.get(track['key'])
            values = radio_rotation.metadata(fact)
            changed |= any(track.get(key) != value for key, value in values.items())
            track.update(values)
        return changed

    def fits(self, track, anchor=None):
        """Only known, clear mismatches invalidate a future song after enrichment."""
        if not self._allowed(track):
            return False
        if self.tuning["theme"] == 1 and not GenrePolicy(1, [], current=anchor, axes=self.axes).allows(track):
            return False
        return True

    def cluster_for(self, track):
        key = track["key"]
        if key in self.membership:
            return self.membership[key]
        if self.group_head and self.modes and not track.get('_radio_fresh'):
            group = live_group_queries.member_keys(self.read_store.conn, [key]).get(key)
            if group in self.pools:
                self.membership[key] = group
                return group
        if self.centroids:
            self._read_vectors([key])
        vector = self.vectors.get(key)
        if vector is not None and self.centroids:
            mid = max(self.centroids, key=lambda mid: _cosine(vector, self.centroids[mid]))
        else:
            family, genre = self.axes.get(track.get('genre'), (None, None))
            def affinity(mid):
                group = self.modes.get(mid, {})
                size = max(1, group.get('size', 0))
                return (sum(count for label, count in group.get('genres', ())
                            if genre and self.axes.get(label, (None, None))[1] == genre) / size,
                        sum(count for label, count in group.get('families', ()) if label == family) / size,
                        self.group_allocation.get(mid, 0.))
            mid = max(self.pools, key=affinity)
        self.membership[key] = mid
        return mid

    def similarity(self, a, b):
        """One local pair, never one song against the library."""
        pair = tuple(sorted((a["key"], b["key"])))
        if pair in self.affinities:
            return self.affinities[pair]
        va, vb = self.vectors.get(a["key"]), self.vectors.get(b["key"])
        if va is not None and vb is not None:
            score = max(0., _cosine(va, vb))
        else:
            axes = self.axes
            fa, fb = (axes.get(track.get('genre'), (None, None))[0] for track in (a, b))
            score = 1 - genre_map.family_distance(fa, fb) if fa and fb else .2
        self.affinities[pair] = score
        if len(self.affinities) > 4096:
            self.affinities.pop(next(iter(self.affinities)))
        return score

    def _context(self, history):
        if not history:
            return next(iter(self.pools))
        recent = history[-8:]
        if self.centroids:
            self._read_vectors([t["key"] for t in recent])
            center = None
            for age, track in enumerate(reversed(recent)):
                vector = self.vectors.get(track["key"])
                if vector is not None:
                    weighted = .8 ** age * vector
                    center = weighted if center is None else center + weighted
            if center is not None:
                return max(self.centroids, key=lambda mid: _cosine(center, self.centroids[mid]))
        votes = {}
        for age, track in enumerate(reversed(recent)):
            mid = self.cluster_for(track)
            votes[mid] = votes.get(mid, 0.0) + .8 ** age
        return max(votes, key=votes.__getitem__)

    def _score(self, track, history, target, feedback, genres):
        mid = self.cluster_for(track)
        recent = history[-8:]
        return radio_ranking.candidate_score(track, prior=self.prior.get(mid, {}).get(track['key'],
            track.get('_radio_catalog_score', self.catalog_scores.get(track['key'], 0))),
            recent=[self.similarity(track, anchor) for anchor in reversed(recent)] if genres.breadth != 1 else [],
            target=self.similarity(track, target) if target and genres.breadth != 1 else None,
            feedback=[(strength, self.similarity(track, self.by_key[key]))
                      for key, strength in list((feedback or {}).items())[-24:] if key in self.by_key],
            tuning=self.tuning, breadth=genres.breadth, genre_bonus=genres.bonus(track),
            now_share=self.now_posterior.get(str(mid), 0), now_gain=self.now_gain,
            group_share=self.group_allocation.get(mid, 0.))

    def _choice_tier(self, eligible, history, target, genres, *, load_vectors=True, preference=None, spaced=False,
                     allow_any_intensity=False):
        eligible = list(eligible)
        allowed = [t for t in eligible if self._allowed(t) and genres.allows(t)
                   and (allow_any_intensity or self.in_intensity_range(t))]
        if load_vectors:
            self._rotation_facts([*allowed, *history[-radio_rotation.WINDOW:]])
        self._artist_credits([*allowed, *history[-radio_rotation.ARTIST_GAP:]])
        if not spaced:
            allowed = radio_rotation.spaced(allowed, history) or allowed
        allowed = radio_rotation.prefer_other_artists(allowed, history)
        allowed = radio_rotation.source(allowed, history, self.tuning['comfort'])
        preference = radio_intensity.rested(preference, allowed, max(self.prepared_at, self.now_sampled_at))
        allowed = radio_intensity.narrow(allowed, preference)
        if genres.breadth == 1 and allowed:
            contrast = max(genres.contrast(t) for t in allowed)
            allowed = [t for t in allowed if genres.contrast(t) == contrast]
        if load_vectors:
            self._read_vectors([t['key'] for t in allowed])
        decisions = {t['key']: dict(allowed=True, contrast=genres.contrast(t),
            fits=self.fits(t, genres.current if genres.pinned else target), artist_gap=radio_rotation.artist_gap(t, history))
            for t in allowed}
        return radio_ranking.choice_tier(allowed, decisions, breadth=genres.breadth)

    def in_intensity_range(self, track):
        return radio_intensity.allows(track, self.tuning['energy'])

    def version_policy(self):
        """All stream choices in one planning pass use the same recording links."""
        query = getattr(getattr(self.read_store, 'tracks', None), 'version_policy', None)
        return self.prepared.planning_fact('radio-version-policy',
            lambda: query() if callable(query) else None)

    def _choose(self, eligible, history, target, feedback, genres, *, other_anchors=(), sequence=False,
                prefetched=False, preference=None, recurring=None, record_recurring=False, spaced=False,
                allow_any_intensity=False):
        eligible = self._choice_tier(eligible, history, target, genres, load_vectors=not prefetched,
                                     preference=preference, spaced=spaced, allow_any_intensity=allow_any_intensity)
        if not eligible:
            return None
        versions = self.version_policy()
        selection = VersionSelection(versions if isinstance(versions, dict) else None)
        values = {}

        def score(track):
            baseline = self._score(track, history, target, feedback, genres)
            projected = baseline
            if recurring is not None:
                from yt_playlist.rec import recurring_choices
                # Genre and family already shape which groups enter the offer.
                projected += recurring.score(recurring_choices.track_cues(track, self.axes), genre_only=False)
            if record_recurring:
                values[track['key']] = baseline, projected
            return projected

        track = radio_ranking.select_next(eligible, history, comfort=self.tuning['comfort'],
            now=max(self.prepared_at, self.now_sampled_at),
            score=score,
            similarity=self.similarity, other_anchors=other_anchors, rng=self.rng,
            journey=self.tuning.get('journey') if sequence else None, axes=self.axes,
            draw_key=selection.draw_key if selection.memberships else None,
            intensity=preference is not None)
        if record_recurring and track is not None and track['key'] in values:
            baseline, projected = values[track['key']]
            return {**track, '_recurring_baseline': baseline, '_recurring_projected': projected}
        return track

    def _genre_modes(self, genres, excluded):
        """Inspect prepared metadata globally; hydrate/score at most four pools.

        Nearby groups can all share one genre. Endpoints must be able to reach
        a contrasting genre, or the pinned genre in another group, directly.
        """
        ranked = []
        for mid in self.pools:
            pool = self._initial_track_group_pool(mid)
            rows = [t for t in pool if not track_excluded(t, excluded)
                    and self._allowed(t) and genres.allows(t)]
            if not rows:
                continue
            priority = max(genres.contrast(t) for t in rows) if not genres.pinned else (0., 0., 0.)
            ranked.append((mid, (priority, self._now(mid))))
        return [mid for mid, _ in sorted(ranked, key=lambda item: item[1], reverse=True)]

    def _genre_pick(self, history, target, feedback, genres, excluded, *, sequence=False):
        self.refresh_exclusions()
        modes = self._genre_modes(genres, excluded)[:GENRE_POOL_LIMIT]
        eligible = [t for mid in modes for t in self._load(mid) if not track_excluded(t, excluded)]
        pick = self._choose(eligible, history, target, feedback, genres, sequence=sequence)
        if pick is not None or not genres.pinned:
            return pick
        return self._catalog_pick(history, target, feedback, genres, excluded, sequence=sequence)

    def _catalog_pick(self, history, target, feedback, genres, excluded, *, other_anchors=(), sequence=False,
                      preference=None, fresh_only=False):
        # Preserve the exact genre when prepared lookahead is exhausted.
        label = genres.key(genres.current)
        if not label:
            return None
        used = {t["key"] for t in history}
        used.update(self.by_video[v]["key"] for v in excluded if v in self.by_video)
        pool = self.catalog_pools.get(label, [])
        eligible = [t for t in pool if not track_excluded(t, excluded) and t["key"] not in used
                    and self._allowed(t) and genres.allows(t)]
        if not eligible:
            # New catalog entries were not present when session feedback built
            # its video exclusions. Apply current global suppressions on refill.
            pool = radio_catalog.themed_pool(self.read_store, genres, excluded, used, self._allowed,
                                            limit=CLUSTER_POOL_LIMIT)
            self.catalog_pools[label] = pool
            for track in pool:
                self.by_key[track["key"]] = track
                if video := track.get('video_id'):
                    self.by_video[video] = track
                if track["key"] not in self.index:
                    self.index[track["key"]] = len(self.tracks)
                    self.tracks.append(track)
            self._energy(pool)
            self._read_vectors([t["key"] for t in pool])
            eligible = pool
        if fresh_only:
            eligible = [track for track in eligible if track.get('_radio_fresh')]
        return self._choose(eligible, history, target, feedback, genres, other_anchors=other_anchors,
                            sequence=sequence, preference=preference)

    def gap_pick(self, history, *, excluded=(), mix_position=None):
        """Give an unconnected Library recording an occasional listening opportunity."""
        if not history or len(history) % GAP_EXPLORATION_INTERVAL != GAP_EXPLORATION_INTERVAL // 2:
            return None
        excluded = set(excluded) | {track['key'] for track in history}
        used = {track['key'] for track in history} | self.blocked
        genres = GenrePolicy(self.tuning['theme'], history, axes=self.axes)
        preference = radio_intensity.preference(self.tuning['energy'], mix_position, history[-1], rng=self.rng)
        with self.prepared.planning_read():
            # Alternate owned Unplayed gaps with unheard Discovery gaps. Both
            # pages use actual queue offers, so weak evidence cannot hide one
            # recording indefinitely behind taste-ranked candidates.
            sources = ('gap_library_tracks', 'gap_discovery_tracks')
            if len(history) // GAP_EXPLORATION_INTERVAL % 2:
                sources = tuple(reversed(sources))
            for source in sources:
                rows = getattr(self.read_store.radio_catalog, source)(excluded=used)
                eligible = [row for row in rows if not track_excluded(row, excluded)
                            and self._allowed(row) and genres.allows(row)]
                self._artist_credits([*eligible, *history[-radio_rotation.ARTIST_GAP:]])
                spaced = radio_rotation.spaced(eligible, history)
                pool = spaced or eligible
                self.retain(pool)
                # Choose the intensity band before taking the least-offered
                # recording inside it. A one-row probe bypasses the mix bias.
                for row in radio_intensity.narrow(pool, preference):
                    pick = self._choose([row], history, None, None, genres,
                                        sequence=True, preference=preference)
                    if pick is not None:
                        return pick
        return None

    def _live_group(self, track):
        if not track or not self.group_head or not self.modes or track.get('_radio_fresh'):
            return None
        reader = self.read_store
        if getattr(reader, 'conn', None) is None:
            return None
        return live_group_queries.member_keys(reader.conn, [track['key']]).get(track['key'])

    def _live_group_pool(self, group, history, excluded, *, genres=None, limit=CLUSTER_POOL_LIMIT):
        if self.prepared.generation is None:
            return []
        used = {t['key'] for t in history} | self.blocked
        used.update(self.by_video[v]['key'] for v in excluded if v in self.by_video)
        allowed = lambda t: self._allowed(t) and (genres is None or genres.allows(t))
        tracks = self.prepared.tracks('radio', group, 'membership', excluded=excluded, used=used,
                                      allowed=allowed, limit=limit, include_display=False,
                                      sample_membership=False, prepare_page=self._page_axes)
        if group is not None:
            for track in tracks:
                track['_radio_mode'] = group
                self.membership.setdefault(track['key'], group)
        self.retain(tracks)
        self._read_vectors([t['key'] for t in tracks])
        self._energy(tracks)
        return tracks

    def _fallback_catalog_pool(self, excluded, used, genres):
        store = self.read_store
        if getattr(store, 'radio_catalog', None) is None:
            return []
        allowed = lambda t: (t['key'] not in used and not track_excluded(t, excluded)
                             and self._allowed(t) and (genres is None or genres.allows(t)))
        try:
            tracks = radio_catalog.fallback_pool(store, allowed, limit=CLUSTER_POOL_LIMIT)
        except Exception:
            return []
        if tracks:
            self.retain(tracks)
            self._read_vectors([t['key'] for t in tracks])
            self._energy(tracks)
        return tracks

    def _group_pick(self, current, history, target, feedback, genres, excluded, *,
                    other_anchors=(), sequence=False, anchor_track=None):
        modes = self._ordered_track_groups(current)
        if self.group_head and genres.breadth == 1:
            self.refresh_exclusions()
            if not (self._tuning_read and self.prepared.has_intensity):
                modes = list(dict.fromkeys([*self._genre_modes(genres, excluded), current, *modes]))
            if self.prepared.has_intensity:
                with self.prepared.planning_read():
                    eligible = self._stored_intensity_candidates(history, excluded, genres, modes, None)
                pick = self._choose(eligible, history, target, feedback, genres,
                                    other_anchors=other_anchors, sequence=sequence)
            else:
                eligible, non_empty = [], 0
                for mid in dict.fromkeys([*modes, *self.pools]):
                    pool = self._cluster_pool(mid, history, excluded, genres=genres)
                    if not pool:
                        continue
                    eligible.extend(pool)
                    non_empty += 1
                    if non_empty >= GENRE_POOL_LIMIT:
                        break
                used = {track['key'] for track in [*history, *eligible]}
                used.update(self.by_video[video]['key'] for video in excluded if video in self.by_video)
                eligible = self._selection_tier(eligible, history, excluded, genres, used, modes,
                                                preference=None, reserved=())
                pick = self._choose(eligible, history, target, feedback, genres,
                                    other_anchors=other_anchors, sequence=sequence)
            if pick is not None:
                return pick
            pool = self._live_group_pool(None, history, excluded, genres=genres)
            if pool:
                pick = self._choose(pool, history, target, feedback, genres,
                                    other_anchors=other_anchors, sequence=sequence)
                if pick is not None:
                    return pick
            used = {track['key'] for track in history}
            used.update(self.by_video[video]['key'] for video in excluded if video in self.by_video)
            pool = self._fallback_catalog_pool(excluded, used, genres)
            if pool:
                return self._choose(pool, history, target, feedback, genres,
                                    other_anchors=other_anchors, sequence=sequence)
            return None
        if genres.pinned:
            genre = genres.key(genres.current)
            modes[1:] = sorted(modes[1:], key=lambda mid: not any(
                self.axes.get(label, (None, None))[1] == genre
                for label, _ in self.modes.get(mid, {}).get('genres', ())))
        elif other_anchors:
            taken = {self.cluster_for(track) for track in other_anchors}
            modes.sort(key=lambda mid: mid in taken)
        self._read_vectors([track['key'] for track in other_anchors])
        wanted = radio_rotation.next_kind(history, self.tuning['comfort'])
        fallback, fallback_gap = None, 0
        tried = set()
        current_empty = False

        def consider(eligible):
            nonlocal fallback, fallback_gap
            if not eligible:
                return None
            pick = self._choose(eligible, history, target, feedback, genres, other_anchors=other_anchors,
                                sequence=sequence)
            if pick is None:
                return None
            gap = radio_rotation.artist_gap(pick, history)
            rotation_matches = pick['_radio_rotation'] == wanted or (genres.pinned and wanted != 'new')
            if gap > radio_rotation.ARTIST_GAP and rotation_matches:
                return pick
            if gap > fallback_gap:
                fallback, fallback_gap = pick, gap
            return None

        for mid in _bounded_track_groups(modes, current):
            tried.add(mid)
            eligible = self._cluster_pool(mid, history, excluded, genres=genres)
            if not eligible:
                if mid == current:
                    current_empty = True
                continue
            pick = consider(eligible)
            if pick is not None:
                return pick

        if fallback is None:
            widening = []
            if current_empty and anchor_track is not None:
                moved = self._live_group(anchor_track)
                if moved and moved not in tried:
                    if moved in self.pools:
                        self.membership[anchor_track['key']] = moved
                        widening.extend(mid for mid in (moved, *self._neighbours(moved)) if mid not in tried)
                    else:
                        pick = consider(self._live_group_pool(moved, history, excluded, genres=genres))
                        if pick is not None:
                            return pick
            if fallback is None:
                nearby = self.tuning['theme'] >= .5
                rest = [mid for mid in self.pools if mid not in tried and mid not in widening]
                rest.sort(key=lambda mid: self._track_group_priority(current, mid, nearby))
                if genres.pinned:
                    genre = genres.key(genres.current)
                    rest.sort(key=lambda mid: not any(
                        self.axes.get(label, (None, None))[1] == genre
                        for label, _ in self.modes.get(mid, {}).get('genres', ())))
                elif other_anchors:
                    taken = {self.cluster_for(track) for track in other_anchors}
                    rest.sort(key=lambda mid: mid in taken)
                non_empty = 0
                for mid in dict.fromkeys([*widening, *rest]):
                    tried.add(mid)
                    eligible = self._cluster_pool(mid, history, excluded, genres=genres)
                    if not eligible:
                        continue
                    non_empty += 1
                    pick = consider(eligible)
                    if pick is not None:
                        return pick
                    if non_empty >= GENRE_POOL_LIMIT:
                        break

        if self.group_head and (wanted == 'new' or fallback is None):
            used = {track['key'] for track in history}
            used.update(self.by_video[video]['key'] for video in excluded if video in self.by_video)
            fresh = self._fresh_reserve(excluded, used, genres)
            self.retain(fresh)
            pick = self._choose(fresh, history, target, feedback, genres, other_anchors=other_anchors,
                                sequence=sequence)
            if pick and radio_rotation.artist_gap(pick, history) >= fallback_gap:
                return pick
            if genres.pinned and wanted == 'new':
                # A matching Discovery recording can arrive after the Fresh
                # rank was prepared. Query the bounded themed catalog before
                # falling back to an owned group track.
                pick = self._catalog_pick(history, target, feedback, genres, excluded,
                                          other_anchors=other_anchors, sequence=sequence,
                                          fresh_only=True)
                if pick is not None:
                    return pick
        if fallback is None and genres.pinned:
            return self._catalog_pick(history, target, feedback, genres, excluded,
                                      other_anchors=other_anchors, sequence=sequence)
        if fallback is None and not genres.pinned:
            pool = self._live_group_pool(None, history, excluded, genres=genres)
            if pool:
                pick = self._choose(pool, history, target, feedback, genres, other_anchors=other_anchors,
                                    sequence=sequence)
                if pick is not None:
                    return pick
            used = {track['key'] for track in history}
            used.update(self.by_video[video]['key'] for video in excluded if video in self.by_video)
            pool = self._fallback_catalog_pool(excluded, used, genres)
            if pool:
                return self._choose(pool, history, target, feedback, genres, other_anchors=other_anchors,
                                    sequence=sequence)
        return fallback

    def startup_tracks(self, history, count):
        """Fill the initial queue from one shortlist per visited prepared group."""
        # The untuned shortcut has no intensity policy. A steered session uses
        # the ordinary picker so startup cannot bypass its range and balance.
        if self.tuning['energy'] != .5 or not self.lazy_modes or not self.cluster_members:
            return None
        selected = []
        seed_group = self.cluster_for(history[0])
        neighbours = self._neighbours(seed_group)
        with self.prepared.planning_read():
            self.refresh_exclusions()
            for group in (seed_group, *neighbours):
                if group not in self.cluster_members:
                    continue
                selected.extend(startup_shortlist(self.prepared, self.read_store, group, count-len(selected),
                    [*history, *selected], allowed=self._allowed, axes=self._page_axes,
                    sample=self.cluster_members[group] > 24))
                if len(selected) == count:
                    break
        return selected

    @property
    def prepared_streams(self):
        return (bool(self.lazy_modes and self.cluster_members)
                and self.tuning['theme'] == self.tuning['energy'] == .5)

    def continuation_groups(self, group):
        return (group, *self._neighbours(group))

    @property
    def can_route_streams(self):
        return len(self.cluster_members) > NEIGHBOUR_COUNT + 1

    def _stream_paths(self, start, *, avoid_entries=()):
        distances = {start: (start,)}
        pending = [start]
        with self.prepared.planning_read():
            # Near/far guides compare routes across the playable groups. Read
            # that set together here, when a guide is actually being planned,
            # instead of preloading it during foreground input capture or
            # issuing one query for every visited group.
            self._read_frontier(self.cluster_members)
            while pending:
                check_cancellable_work()
                frontier, pending = pending, []
                for group in frontier:
                    path = distances[group]
                    for neighbor in self._neighbours(group):
                        if (neighbor in self.cluster_members and neighbor not in distances
                                and (group != start or neighbor not in avoid_entries)):
                            distances[neighbor] = (*path, neighbor)
                            if len(distances[neighbor]) < STREAM_DESTINATION_DISTANCE:
                                pending.append(neighbor)
        return distances

    def _stream_link_affinity(self, left, right):
        left, right = self.modes.get(left, {}), self.modes.get(right, {})
        family = max((1 - genre_map.family_distance(a, b)
                      for a, _ in left.get('families', ()) for b, _ in right.get('families', ())), default=0.)
        a, b = left.get('medians', {}), right.get('medians', {})
        differences = [abs(a[dimension] - b[dimension]) for dimension in a.keys() & b.keys()]
        sound = 1 - sum(differences) / len(differences) if differences else 0.
        return family, sound

    def _stream_crossing(self, start, destination, paths, local):
        """Join the two neighborhoods using their strongest musical connection."""
        entries = [group for group in self._neighbours(start) if len(paths.get(group, ())) == 2] or [start]
        arrivals = [group for group in self._neighbours(destination)
                    if group in self.cluster_members and group not in local and group != destination]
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
        self.refresh_exclusions()
        start = self._context(history) if history else self.cluster_for(anchor)
        genres = GenrePolicy(self.tuning['theme'], history, current=history[-1] if history else anchor,
                             axes=self.axes)
        paths = self.prepared.planning_fact(('radio-stream-paths', start), lambda: self._stream_paths(start))
        local = set(self.continuation_groups(start))
        groups = sorted(self.cluster_members.keys() - local, key=lambda group: (
            len(paths[group]) if group in paths else math.inf, -self._group_affinity(start, group), group))
        if distant:
            groups.reverse()

        ranked = None
        if picker is not None:
            pinned = genres.key(genres.current) if genres.pinned else None
            rows = self._fill_ranks(energy, pinned)
            used = {track['key'] for track in history}
            used.update(self.by_video[video]['key'] for video in excluded if video in self.by_video)
            ranked = {}
            for row in rows:
                group = row['mode_key']
                if (row['purpose'] == 'membership' and group not in local and group not in ranked
                        and not track_excluded(row, excluded) and row['key'] not in used
                        and self._allowed(row) and genres.allows(row)):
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
        self._read_vectors([target['key']])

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
                    return self.next_track(sequence, target=waypoint, feedback=feedback, excluded=blocked,
                                           current=current, mix_position=position, reserved=reserved)
                track = self.next_in_pool(pools[group], sequence, target, feedback, blocked,
                    include_fresh=True, mix_position=position, require_spacing=True,
                    recurring=recurring if step == 1 else None, record_recurring=record_recurring and step == 1)
                if track is not None:
                    return track
            return None

        return pick

    def stream_pool(self, group, history, excluded, *, limit=32, spaced=False, genres=None):
        if group not in self.cluster_members:
            return []

        if spaced:
            self._artist_credits(history[-radio_rotation.ARTIST_GAP:])

        def prepare_page(reader, rows):
            self._page_axes(reader, rows)
            if spaced:
                # The prepared page is already in memory. Resolve credits before
                # filtering it so a deep scan can get past collaborator variants.
                self._artist_credits(rows)

        def allowed(track):
            return (self._allowed(track) and (genres is None or genres.allows(track))
                    and (not spaced or radio_rotation.artist_gap(track, history) > radio_rotation.ARTIST_GAP))

        tracks = self.prepared.tracks('radio', group, 'membership', allowed=allowed,
            excluded=excluded, used={t['key'] for t in history}, limit=limit, include_display=False,
            sample_membership=not spaced and self.cluster_members[group] > 32, prepare_page=prepare_page)
        for track in tracks:
            track['_radio_mode'] = group
            self.membership.setdefault(track['key'], group)
        self.retain(tracks)
        self._read_vectors([t['key'] for t in [*tracks, *history[-8:]]])
        return tracks

    def stream_picker(self, group, *, anchor=None):
        """Try the stream's group and its neighbours before relaxing artist spacing."""
        self.refresh_exclusions()
        groups = list(self.continuation_groups(group))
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
                    moved = self._live_group(anchor)
                    if moved and moved != group:
                        if moved in self.pools:
                            self.membership[anchor['key']] = moved
                            extras = [mid for mid in (moved, *self._neighbours(moved)) if mid not in groups]
                            groups[1:1] = extras
                        else:
                            live = self._live_group_pool(moved, history, excluded, limit=32)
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
                if self.cluster_members.get(nearby, 0) > len(pool):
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
        if not self._tuning_read:
            return None
        self._page_axes(self.read_store, history[-8:])
        genres = GenrePolicy(self.tuning['theme'], history, axes=self.axes)
        context = self.cluster_for(anchor)
        if mix_position is not None or self.tuning['energy'] != radio_intensity.NEUTRAL:
            picker = self.tuned_fill_picker(history, energy=True)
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
            self.finish_tuned_fill(heads)
            return heads if len(heads) == 4 else None
        preference = None
        order = self._ordered_track_groups(context)
        if preference is not None or genres.pinned or genres.breadth == 1:
            pool = self._tuned_group_shortlist(history, excluded, genres, order, preference)
            if pool is None:
                if not self.prepared.has_intensity:
                    return None
                pool = self._stored_intensity_candidates(history, excluded, genres, order, preference, heads=True)
        else:
            pool, groups = [], set()
            for group in dict.fromkeys([context, *order, *self.pools]):
                tracks = self.stream_pool(group, history, excluded, limit=16)
                if tracks:
                    groups.add(group)
                    pool.extend(tracks)
                if len(groups) == 4:
                    break
            wanted = radio_rotation.next_kind(history, self.tuning['comfort'])
            if wanted == 'new' and not any(track['_radio_rotation'] == wanted for track in pool):
                used = {track['key'] for track in [*history, *pool]}
                fresh = self._fresh_reserve(excluded, used, genres)
                self.retain(fresh)
                self._read_vectors([track['key'] for track in fresh])
                pool.extend(fresh)
        catalog = {track['key'] for track in pool if track.pop('_radio_catalog_only', False)}
        self._artist_credits([*pool, *history[-radio_rotation.ARTIST_GAP:]])
        heads, groups = [], set()
        for _ in range(4):
            tier = radio_intensity.narrow(pool, preference)
            tier = [track for track in tier if track['key'] not in catalog] or tier
            tier = radio_rotation.spaced(tier, history) or tier
            tier = radio_rotation.spaced(tier, heads) or tier
            distinct = [track for track in tier if self.cluster_for(track) not in groups]
            active = [track for track in distinct if self.cluster_for(track) == context] if not heads else []
            pick = self.next_in_pool(active or distinct or tier, history, anchor if not heads else None,
                                     feedback, excluded, other_anchors=heads, mix_position=mix_position)
            if pick is None:
                break
            heads.append(pick)
            groups.add(self.cluster_for(pick))
            excluded = excluded | {pick['key']}
            pool = [track for track in pool if track['key'] != pick['key']]
        return heads if len(heads) == 4 else None

    def _tuned_group_shortlist(self, history, excluded, genres, group_order, preference):
        pinned_genre = genres.key(genres.current) if genres.pinned and preference is not None else None
        rows = self.prepared.tuning_ranks('membership', energy=preference is not None,
                                          pinned_genre=pinned_genre,
                                          maximum_duration=self.maximum_length)
        if rows is None:
            return None
        used = {track['key'] for track in history}
        used.update(self.by_video[video]['key'] for video in excluded if video in self.by_video)
        order = {mid: index for index, mid in enumerate(dict.fromkeys([*group_order, *self.pools]))}
        by_group, catalog = defaultdict(list), defaultdict(list)
        eclectic = genres.breadth == 1 and genres.recent

        def priority(row):
            return radio_intensity.track_priority(row, preference)

        def contrast(row):
            return tuple(-value for value in genres.contrast(row)) if eclectic else ()

        for row in self._eligible_tuning_ranks(rows, excluded, used, genres):
            if not math.isfinite(priority(row)):
                continue
            if row['purpose'] == 'catalog':
                catalog[priority(row)].append(row)
            elif row['mode_key'] in self.cluster_members:
                by_group[row['mode_key']].append(row)
        groups = []
        for mid, members in by_group.items():
            members.sort(key=lambda row: (priority(row), contrast(row), row['rank']))
            witness = members[0]
            groups.append((priority(witness), contrast(witness), order[mid], mid))
        shortlist = [row for _, _, _, mid in sorted(groups)[:GENRE_POOL_LIMIT] for row in by_group[mid][:16]]
        # Keep enough distinct catalog alternatives for all four heads.
        published = {row['key'] for row in shortlist}
        alternatives = {}
        for tier in sorted(catalog):
            for row in catalog[tier]:
                if row['key'] not in published:
                    alternatives.setdefault(row['key'], row)
            if len(alternatives) >= 4:
                break
        shortlist.extend(list(alternatives.values())[:4])
        tracks = self.prepared.hydrate_tuning_ranks(shortlist)
        for row, track in zip(shortlist, tracks):
            if row['purpose'] == 'membership':
                track['_radio_mode'] = self.membership[track['key']] = row['mode_key']
            else:
                track['_radio_catalog_only'] = True
            track['_radio_catalog_score'] = row['score'] or 0
        self.retain(tracks)

        wanted = radio_rotation.next_kind(history, self.tuning['comfort'])
        if wanted == 'new' and not any(track['_radio_rotation'] == wanted for track in tracks):
            used.update(track['key'] for track in tracks)
            fresh = self.prepared.tuning_ranks('fresh', energy=preference is not None,
                                               maximum_duration=self.maximum_length)
            if fresh is None:
                reserve = self._fresh_reserve(excluded, used, genres)
            else:
                eligible = sorted((row for row in self._eligible_tuning_ranks(fresh, excluded, used, genres)
                                   if math.isfinite(priority(row))), key=priority)
                reserve = self.prepared.hydrate_tuning_ranks(eligible[:CLUSTER_POOL_LIMIT])
                for index, track in enumerate(reserve):
                    track['_radio_catalog_score'] = 1 - index / CLUSTER_POOL_LIMIT
            self.retain(reserve)
            tracks.extend(track for track in reserve if track['_radio_rotation'] == 'new')
        self._read_vectors([track['key'] for track in tracks])
        return tracks

    def _eligible_tuning_ranks(self, rows, excluded, used, genres):
        self._page_axes(self.read_store, rows)
        for row in rows:
            if row['key'] not in used and not track_excluded(row, excluded) and self._allowed(row) and genres.allows(row):
                yield row

    def tuned_fill_picker(self, history, *, energy, current=None):
        """Share current candidate evidence across positions in one planning pass."""
        current_genre = GenrePolicy(self.tuning['theme'], history, current=current, axes=self.axes)
        pinned_genre = current_genre.key(current_genre.current) if current_genre.pinned else None
        return self.prepared.planning_fact(('radio-fill-picker', energy, pinned_genre),
            lambda: self._ranked_fill_picker(history, energy, pinned_genre))

    def _fill_ranks(self, energy, pinned_genre):
        return self.prepared.tuning_ranks('membership', energy=energy or bool(self.tuning.get('journey')),
                                         include_fresh=True, pinned_genre=pinned_genre,
                                         maximum_duration=self.maximum_length)

    def _ranked_fill_picker(self, history, energy, pinned_genre):
        rows = self._fill_ranks(energy, pinned_genre)
        if rows is None:
            return None
        self._page_axes(self.read_store, rows)
        video_keys = {row['video_id']: row['key'] for row in rows if row.get('video_id')}
        bands, catalog = defaultdict(list), defaultdict(list)
        for row in rows:
            if row['purpose'] == 'membership' and row['mode_key'] not in self.pools:
                continue
            if not self._allowed(row):
                continue
            if energy and not radio_intensity.allows(row, self.tuning['energy']):
                continue
            row.update(radio_rotation.metadata(dict(heard=row['heard'], owned=not row['_radio_fresh'],
                                                     last_started=row['last_started'], last_offered=row['last_offered'])))
            lane = catalog if row['purpose'] == 'catalog' else bands
            intensity = row['intensity_evidence']
            lane[None if intensity is None else radio_intensity.band(intensity)].append(row)
        self._artist_credits([row for lane in (bands, catalog) for rows in lane.values() for row in rows])
        hydrated = {}
        self._rotation_facts(history[-radio_rotation.WINDOW:])

        def pick(sequence, target, feedback, excluded, current, position, reserved, *, other_anchors=(),
                 preferred_group=None, waypoints=(), recurring=None, record_recurring=False):
            check_cancellable_work()
            genre_history = [*sequence, *other_anchors] if other_anchors else sequence
            genres = GenrePolicy(self.tuning['theme'], genre_history, current=current, axes=self.axes)
            preference = radio_intensity.preference(self.tuning['energy'], position, sequence[-1] if sequence else None,
                                                     rng=self.rng)
            used = {track['key'] for track in sequence}
            used.update(self.by_video[video]['key'] for video in excluded if video in self.by_video)
            used.update(video_keys[video] for video in excluded if video in video_keys)
            self._artist_credits(sequence[-radio_rotation.ARTIST_GAP:])
            eligible = self._fill_tier(bands, catalog, preference, sequence, self.tuning['comfort'],
                                       used, excluded, genres, now=max(self.prepared_at, self.now_sampled_at))
            if not eligible:
                return None
            wanted = radio_rotation.next_kind(sequence, self.tuning['comfort'],
                                               {row['_radio_rotation'] for row in eligible})
            if reserved:
                eligible = [row for row in eligible if not track_excluded(row, reserved)] or eligible
            if other_anchors:
                eligible = radio_rotation.spaced(eligible, other_anchors) or eligible
            if waypoints:
                # A shortlist spanning four groups can let the same high-ranked
                # artist override both routes. Follow the waypoint within the
                # eligible tier before widening to its neighborhood.
                available = {row['mode_key'] for row in eligible}
                waypoint = next((group for group in waypoints if group in available), None)
                if waypoint is not None:
                    eligible = [row for row in eligible if row['mode_key'] == waypoint]
            self._artist_credits([*eligible, *sequence[-radio_rotation.ARTIST_GAP:]])
            context = self.cluster_for(target or current) if target or current else self._context(sequence)
            if preferred_group is not None:
                context = preferred_group
            preferred = () if preferred_group is None else (preferred_group,)
            order = list(dict.fromkeys([*preferred, *self._ordered_track_groups(context), *self.pools]))
            if other_anchors and not genres.pinned:
                taken = {self.cluster_for(track) for track in other_anchors}
                order.sort(key=lambda group: group in taken)
            rows = self._fill_shortlist(eligible, sequence, genres, order, wanted,
                                       now=max(self.prepared_at, self.now_sampled_at), spaced=True)
            missing = [row for row in rows if (row['pool_id'], row['rank']) not in hydrated]
            new = self.prepared.hydrate_tuning_ranks(missing)
            for row, track in zip(missing, new, strict=True):
                if row['purpose'] == 'membership':
                    track['_radio_mode'] = self.membership[track['key']] = row['mode_key']
                    track['_radio_catalog_score'] = row['score'] or 0
                elif row['purpose'] == 'fresh':
                    track['_radio_catalog_score'] = 1 / (1 + row['rank'])
                else:
                    track['_radio_catalog_score'] = 0.
                for field in ('_radio_rotation', '_radio_fresh', '_radio_last_started', '_radio_last_offered'):
                    track[field] = row[field]
                track['_radio_intensity'] = row['intensity_evidence']
                track['_radio_intensity_confidence'] = row['intensity_confidence']
                track['_radio_chill'] = row['chill_evidence']
                hydrated[row['pool_id'], row['rank']] = track
            self._read_vectors([track['key'] for track in new])
            tracks = [hydrated[row['pool_id'], row['rank']] for row in rows]
            return self._choose(tracks, sequence, target, feedback, genres, sequence=not other_anchors,
                                prefetched=True, other_anchors=other_anchors, recurring=recurring,
                                record_recurring=record_recurring, preference=preference, spaced=True)

        return pick

    def finish_tuned_fill(self, tracks):
        picks = [track for track in tracks if '_radio_intensity' in track]
        for track in picks:
            track.pop('_radio_intensity')
            track.pop('_radio_intensity_confidence', None)
            track.pop('_radio_chill', None)
        self.retain(picks, rotation_loaded=True)

    @staticmethod
    def _fill_tier(bands, catalog, preference, history, comfort, used, excluded, genres, *, now):
        """Keep the due listening category before drawing its permitted intensity band."""
        def eligible(rows):
            matches = {}
            for row in rows:
                if row['key'] in used or track_excluded(row, excluded):
                    continue
                label = row['genre']
                if label not in matches:
                    matches[label] = genres.allows(row)
                if matches[label]:
                    yield row

        available = [row for lane in (bands, catalog) for rows in lane.values() for row in eligible(rows)
                     if preference is None or radio_intensity.allows(row, preference.share)]
        available = radio_rotation.spaced(available, history) or available
        available = radio_rotation.prefer_other_artists(available, history)
        wanted = radio_rotation.next_kind(history, comfort, {row['_radio_rotation'] for row in available})
        if wanted is not None:
            available = [row for row in available if row['_radio_rotation'] == wanted]
        preference = radio_intensity.rested(preference, available, now)
        levels = defaultdict(lambda: ([], []))
        for row in available:
            priority = radio_intensity.track_priority(row, preference)
            levels[priority][row['purpose'] == 'catalog'].append(row)
        fresh_fallback = []
        for priority in sorted(levels):
            tier, exact_genre = levels[priority]
            members, fresh = {}, {}
            for row in tier:
                dest = fresh if row['purpose'] == 'fresh' else members
                dest.setdefault(row['key'], row)
            if wanted == 'new' and (members or fresh):
                return list({**fresh, **members}.values())
            if members:
                return list(members.values())
            if fresh and not fresh_fallback:
                fresh_fallback = list(fresh.values())
            if preference is None and fresh_fallback:
                return fresh_fallback
            if exact_genre:
                return exact_genre
        return fresh_fallback

    def _live_energy_pick(self, history, target, feedback, excluded, current, position, reserved, *,
                          other_anchors=()):
        with self.prepared.planning_read():
            evidence = [*history[-8:], *other_anchors]
            if current is not None:
                evidence.append(current)
            self.tuning_inputs(evidence, self.eligibility_at)
            picker = self.tuned_fill_picker(history, energy=True, current=current)
            if picker is None:
                return None
            pick = picker(history, target, feedback, excluded, current, position, reserved,
                          other_anchors=other_anchors)
            if pick is not None:
                self.finish_tuned_fill([pick])
            return pick

    @staticmethod
    def _fill_shortlist(rows, history, genres, order, wanted, *, now, spaced=False):
        if genres.breadth == 1:
            contrast = {label: genres.contrast({'genre': label}) for label in {row['genre'] for row in rows}}
            best = max(contrast.values())
            rows = [row for row in rows if contrast[row['genre']] == best]
        if not spaced:
            rows = radio_rotation.spaced(rows, history) or rows
        groups = defaultdict(list)
        for row in rows:
            groups[row['mode_key'] if row['purpose'] == 'membership' else None].append(row)
        group_rank = {group: index for index, group in enumerate(order)}
        members = sorted((group for group in groups if group is not None),
                         key=lambda group: (not any(row['_radio_rotation'] == wanted for row in groups[group]),
                                            group_rank[group]))
        # Only the shortlist needs vectors. The energy and genre tiers above
        # consider every eligible published recording.
        result = []
        for group in [*members[:GENRE_POOL_LIMIT], None]:
            ranked = sorted(groups[group], key=lambda row: (-radio_rotation.artist_gap(row, history),
                -(.2 * (row['score'] or 0) - radio_rotation.repetition(row, now)), row['rank']))
            result.extend(radio_rotation.reserve(ranked, 16, .5) if wanted is not None else ranked[:16])
        return result

    def alternative_pools(self, history, active, retained, count, excluded, depth, *, recurring=None):
        """Choose the groups for the menu before scoring any of its anchors."""
        context = self.cluster_for(history[0]) if len(history) == 1 else self._context(history)
        active_group = self.cluster_for(active)
        taken = [self.cluster_for(track) for track in retained]
        groups = [mid for mid in self.pools if mid in self.cluster_members and mid not in [active_group, *taken]]
        context_scores = self._recurring_group_scores(groups, recurring) if recurring else {}
        result, short = [], []
        while groups and len(result) < count:
            check_cancellable_work()

            def priority(group):
                overlap = max((self._group_affinity(old, group) for old in taken), default=0.)
                return self._track_group_priority(context, group, True) + .65 * overlap - context_scores.get(group, 0.)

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
        keys.update(self.by_video[video]['key'] for video in excluded if video in self.by_video)
        eligible = [track for track in pool if not track_excluded(track, excluded) and track['key'] not in keys]
        genres = GenrePolicy(self.tuning['theme'], history, axes=self.axes)
        if include_fresh and self.group_head and pool and radio_rotation.next_kind(history, self.tuning['comfort']) == 'new':
            # Admit discoveries in the stream's track group or sharing its exact
            # genre, then use the normal choice tier.
            reference = pool[0]
            group, genre_key = self.cluster_for(reference), genres.key(reference)
            fresh = self._fresh_reserve(excluded, keys | {track['key'] for track in eligible}, genres)
            self.retain(fresh)
            self._read_vectors([track['key'] for track in fresh])
            eligible.extend(track for track in fresh
                            if self.cluster_for(track) == group or (genre_key and genres.key(track) == genre_key))
        if require_spacing:
            # Prepared candidates have credits; playback history may still be a
            # saved session without them. Compare the same identity form on both.
            self._artist_credits([*eligible, *history[-radio_rotation.ARTIST_GAP:]])
            eligible = radio_rotation.spaced(eligible, history)
        preference = radio_intensity.preference(self.tuning['energy'], mix_position, history[-1] if history else None,
                                                 rng=self.rng)
        return self._choose(eligible, history, target, feedback, genres, other_anchors=other_anchors,
                            sequence=target is not None, prefetched=True, preference=preference,
                            recurring=recurring, record_recurring=record_recurring)

    def recurring_now(self, decision, now, history=(), started_at=None, *, observed_plays=0):
        return recurring_context(self.read_store, now, decision, None, self.axes,
                                 self.tuning, history, started_at, observed_plays=observed_plays)

    def seed_offer(self, n=16):
        """Spread the art grid across prepared regions with bounded sparse-pool hydration."""
        with self.prepared.planning_read():
            return self._seed_offer(n)

    def _seed_offer(self, n):
        self._load_taxonomy()
        self.refresh_exclusions()
        captured, recurring = self.recurring_now('radio_seed', self.prepared_at)
        self.seed_recurring = captured, recurring
        modes = list(self.pools)
        self.rng.shuffle(modes)
        if self.group_allocation or recurring:
            context_scores = self._recurring_group_scores(modes, recurring) if recurring else {}
            modes.sort(key=lambda mid: self._seed_priority(mid) * math.exp(-context_scores.get(mid, 0.)))
        if self.cluster_members:
            for mid in modes[:min(n, GENRE_POOL_LIMIT)]:
                self._cluster_pool(mid, [], set())
        pools = {}
        replayed = set()
        initial_batch = modes[:n]
        for mid in initial_batch:
            pools[mid] = self._initial_track_group_pool(mid)
        if pools:
            replayed.update(replayed_seed_keys(
                self.read_store, [track for pool in pools.values() for track in pool], self.eligibility_at))
        selected, used, artists = [], set(), defaultdict(int)
        for repeat in range(n):
            while len(selected) < n:
                added = False
                for mid in modes:
                    if mid not in pools:
                        pools[mid] = self._initial_track_group_pool(mid)
                        if pools[mid]:
                            replayed.update(replayed_seed_keys(self.read_store, pools[mid], self.eligibility_at))
                    eligible = [t for t in pools[mid]
                                if t['key'] not in used and t['key'] not in replayed and self._allowed(t)
                                and artists[seed_artist(t) or f"unknown:{t['key']}"] == repeat]
                    if not eligible:
                        continue
                    # The seed establishes the genre; an empty history cannot pin it.
                    genres = GenrePolicy(.5, [], axes=self.axes)
                    track = self._choose(eligible, selected, None, None, genres,
                                         recurring=recurring, record_recurring=True)
                    if track is None:
                        continue
                    selected.append(track)
                    used.add(track['key'])
                    artists[seed_artist(track) or f"unknown:{track['key']}"] += 1
                    added = True
                    if len(selected) == n:
                        break
                if not added:
                    break
            if len(selected) == n:
                break
        return selected

    def _recurring_group_scores(self, groups, recurring):
        from yt_playlist.rec import recurring_choices

        groups = [key for key in groups if key in self.modes]
        if not groups:
            return {}
        self._load_taxonomy()
        return {key: recurring.score(recurring_choices.group_cues(self.modes[key], self.axes), genre_only=True)
                for key in groups}

    def _seed_priority(self, mid):
        # Keep every group in the rotation, but spend the earliest slots in
        # proportion to adaptive allocation when groups outnumber the offer.
        weight = .1 / len(self.pools) + .9 * self.group_allocation.get(mid, 0.)
        return -math.log(max(self.rng.random(), 1e-12)) / weight

    def _collect_unplayed_candidates(self, history, excluded, *, current=None, genres=None,
                                     family=None, require_intensity=True, nearest_intensity=False,
                                     other_anchors=()):
        self.refresh_exclusions()
        used = {t['key'] for t in history} | self.blocked
        used.update(self.by_video[v]['key'] for v in excluded if v in self.by_video)
        if family is not None:
            self._load_taxonomy()

        def matches(track):
            if track['key'] in used or track_excluded(track, excluded) or not self._allowed(track):
                return False
            if genres is not None and not genres.allows(track):
                return False
            if family is not None and self.axes.get(track.get('genre'), (None, None))[0] != family:
                return False
            if require_intensity and not self.in_intensity_range(track):
                return False
            return True

        anchor = current or (history[-1] if history else None)
        context = self.cluster_for(anchor) if anchor and self.pools else next(iter(self.pools), None)
        nearby = self.tuning['theme'] >= .5
        order = [mid for mid in self.pools]
        if context in self.pools:
            order.sort(key=lambda mid: (mid != context, self._track_group_priority(context, mid, nearby)))
        if nearest_intensity and self.prepared.has_intensity:
            share = self.tuning['energy']
            headings = self.prepared.intensity_headings()

            def group_band_distance(mid):
                bands = headings.get(mid, {})
                best = min((abs(band / radio_intensity.RESOLUTION - share)
                            for band, labels in bands.items()
                            if any(self._genre_allowed(label)
                                   and (genres is None or genres.allows({'genre': label}))
                                   and (family is None or self.axes.get(label, (None, None))[0] == family)
                                   for label in labels)),
                           default=math.inf)
                return best

            order.sort(key=group_band_distance)
        if family is not None:
            order.sort(key=lambda mid: not any(
                label == family for label, _ in self.modes.get(mid, {}).get('families', ())))
        if genres is not None and genres.pinned:
            genre = genres.key(genres.current)
            order.sort(key=lambda mid: not any(
                self.axes.get(label, (None, None))[1] == genre
                for label, _ in self.modes.get(mid, {}).get('genres', ())))
        elif other_anchors:
            taken = {self.cluster_for(track) for track in other_anchors}
            order.sort(key=lambda mid: mid in taken)

        eligible, seen, non_empty = [], set(), 0
        per_pool = max(1, CLUSTER_POOL_LIMIT // GENRE_POOL_LIMIT)
        for mid in order:
            raw = (self._cluster_pool(mid, history, excluded, genres=genres)
                   if self.cluster_members else self._load(mid))
            found = [t for t in raw if t['key'] not in seen and matches(t)]
            if not found:
                continue
            non_empty += 1
            for track in found[:per_pool]:
                seen.add(track['key'])
                eligible.append(track)
            if non_empty >= GENRE_POOL_LIMIT or len(eligible) >= CLUSTER_POOL_LIMIT:
                break
        if not eligible and self.group_head:
            fresh = [t for t in self._fresh_reserve(excluded, used, genres) if t['key'] not in seen and matches(t)]
            if fresh:
                self.retain(fresh)
                eligible.extend(fresh[:CLUSTER_POOL_LIMIT])
                seen.update(t['key'] for t in fresh[:CLUSTER_POOL_LIMIT])
        if not eligible and self.prepared.generation is not None:
            live = [t for t in self._live_group_pool(None, history, excluded, genres=genres)
                    if t['key'] not in seen and matches(t)]
            if live:
                eligible.extend(live[:CLUSTER_POOL_LIMIT])
                seen.update(t['key'] for t in live[:CLUSTER_POOL_LIMIT])
        if not eligible:
            fallback = [t for t in self._fallback_catalog_pool(excluded, used, genres)
                        if t['key'] not in seen and matches(t)]
            if fallback:
                eligible.extend(fallback[:CLUSTER_POOL_LIMIT])
        return eligible[:CLUSTER_POOL_LIMIT]

    def _nearest_intensity_pick(self, eligible, history, target, feedback, genres, *,
                                other_anchors=(), sequence=False):
        if not eligible:
            return None
        share = self.tuning['energy']

        def distance(track):
            value = radio_intensity.evidence(track)
            if value is None:
                calm = radio_intensity.chill_evidence(track)
                if calm is not None and share < radio_intensity.NEUTRAL:
                    return (0, abs((1 - calm) - share))
                return (1, abs(radio_intensity.NEUTRAL - share))
            return (0, abs(value - share))

        ranked = [(distance(track), track) for track in eligible]
        best_tier, best_dist = min(key for key, _ in ranked)
        band = [track for (tier, dist), track in ranked if tier == best_tier and dist <= best_dist + .05]
        return self._choose(band, history, target, feedback, genres, other_anchors=other_anchors,
                            sequence=sequence, allow_any_intensity=True)

    def _replay_pick(self, history, hard_excluded, *, current=None, other_anchors=(), replay_history=None):
        """Replay the oldest played eligible track when no unplayed allowed tracks remain."""
        source = history if replay_history is None else replay_history
        if not source:
            return None
        self.refresh_exclusions()
        latest = {}
        for index, track in enumerate(source):
            latest[track['key']] = (index, track)
        ordered = [track for _, track in sorted(latest.values(), key=lambda item: item[0])]
        blocked = set(hard_excluded)
        if history:
            blocked.add(history[-1]['key'])
        if current is not None:
            blocked.add(current['key'])
        eligible = [track for track in ordered
                    if not track.get('unplayed')
                    and not track_excluded(track, blocked)
                    and self._allowed(track)]
        if not eligible:
            return None
        preferred = eligible
        if other_anchors:
            taken = {track['key'] for track in other_anchors}
            distinct = [track for track in preferred if track['key'] not in taken]
            if distinct:
                preferred = distinct
        chosen = dict(preferred[0])
        chosen['_radio_replay'] = True
        observed = current or history[-1]
        if self.tuning['theme'] == 1:
            genres = GenrePolicy(1, history, current=observed, axes=self.axes)
            if not genres.allows(chosen):
                chosen['_radio_relaxed_genre'] = genres.key(observed) or True
        if not self.in_intensity_range(chosen):
            chosen['_radio_relaxed_intensity'] = round(self.tuning['energy'], 4)
        return chosen

    def _relaxed_pick(self, history, *, excluded, hard_excluded, target, feedback, current,
                      mix_position, other_anchors=(), sequence=False, replay_history=None):
        """Progressively relax genre pin, then intensity range, then replay oldest played."""
        observed = current or (history[-1] if history else None)
        pinned = self.tuning['theme'] == 1
        pinned_token = (GenrePolicy(1, history, current=observed, axes=self.axes).key(observed) or True) if pinned else None
        intensity_active = self.tuning['energy'] != radio_intensity.NEUTRAL or mix_position is not None
        energy_token = round(self.tuning['energy'], 4)
        preference = radio_intensity.preference(self.tuning['energy'], mix_position, history[-1] if history else None,
                                                rng=self.rng)
        relaxed_genres = GenrePolicy(.5, history, current=observed, axes=self.axes)

        # 1. Relax exact genre pin (same genre family first, then any genre) while keeping intensity.
        if pinned:
            family = self.axes.get((observed or {}).get('genre'), (None, None))[0]
            if family:
                pool = self._collect_unplayed_candidates(history, excluded, current=observed,
                                                         family=family, require_intensity=True,
                                                         other_anchors=other_anchors)
                pick = self._choose(pool, history, target, feedback, relaxed_genres,
                                    other_anchors=other_anchors, sequence=sequence, preference=preference)
                if pick is not None:
                    return {**pick, '_radio_relaxed_genre': pinned_token}
            if preference is not None:
                context = (self.cluster_for(target or observed)
                           if (target or observed) and self.pools else next(iter(self.pools), None))
                groups = self._ordered_track_groups(context) if context in self.pools else list(self.pools)
                if other_anchors:
                    taken = {self.cluster_for(track) for track in other_anchors}
                    groups.sort(key=lambda mid: mid in taken)
                eligible = self._intensity_candidates(history, excluded, relaxed_genres, groups, preference)
                pick = self._choose(eligible, history, target, feedback, relaxed_genres,
                                    other_anchors=other_anchors, sequence=sequence, preference=preference)
                if pick is not None:
                    return {**pick, '_radio_relaxed_genre': pinned_token}
            pool = self._collect_unplayed_candidates(history, excluded, current=observed,
                                                     require_intensity=True, other_anchors=other_anchors)
            pick = self._choose(pool, history, target, feedback, relaxed_genres,
                                other_anchors=other_anchors, sequence=sequence, preference=preference)
            if pick is not None:
                return {**pick, '_radio_relaxed_genre': pinned_token}

        # 2. Relax intensity range to nearest intensity (trying pinned genre, then family, then any genre).
        if intensity_active:
            attempts = []
            if pinned:
                pinned_genres = GenrePolicy(1, history, current=observed, axes=self.axes)
                attempts.append((pinned_genres, None, False))
                family = self.axes.get((observed or {}).get('genre'), (None, None))[0]
                if family:
                    attempts.append((relaxed_genres, family, True))
                attempts.append((relaxed_genres, None, True))
            else:
                attempts.append((relaxed_genres, None, False))
            for attempt_genres, family, relaxed_genre in attempts:
                pool = self._collect_unplayed_candidates(history, excluded, current=observed,
                                                         genres=attempt_genres if attempt_genres.pinned else None,
                                                         family=family, require_intensity=False,
                                                         nearest_intensity=True, other_anchors=other_anchors)
                pick = self._nearest_intensity_pick(pool, history, target, feedback, attempt_genres,
                                                    other_anchors=other_anchors, sequence=sequence)
                if pick is not None:
                    result = {**pick, '_radio_relaxed_intensity': energy_token}
                    if relaxed_genre:
                        result['_radio_relaxed_genre'] = pinned_token
                    return result

        # Ensure any remaining unplayed eligible catalog track is chosen before replaying history.
        if not pinned and not intensity_active:
            pool = self._collect_unplayed_candidates(history, excluded, current=observed,
                                                     require_intensity=True, other_anchors=other_anchors)
            pick = self._choose(pool, history, target, feedback, relaxed_genres,
                                other_anchors=other_anchors, sequence=sequence)
            if pick is not None:
                return pick

        # 3. Every unplayed allowed track is exhausted: replay oldest played eligible track.
        return self._replay_pick(history, hard_excluded, current=observed, other_anchors=other_anchors,
                                 replay_history=replay_history)

    def _primary_next_track(self, history, *, excluded, target, feedback, current, mix_position, reserved):
        if (mix_position is not None and self.lazy_modes and self.cluster_members
                and self.prepared.generation is not None):
            return self._live_energy_pick(history, target, feedback, excluded, current, mix_position, reserved)
        preference = radio_intensity.preference(self.tuning['energy'], mix_position, history[-1] if history else None,
                                                rng=self.rng)
        if preference is not None:
            excluded = set(excluded) | {t['key'] for t in history}
            context = self.cluster_for(target or current or history[-1]) if (target or current or history) else next(iter(self.pools))
            genres = GenrePolicy(self.tuning['theme'], history, current=current, axes=self.axes)
            groups = self._intensity_group_order(context, genres, excluded)
            eligible = self._intensity_candidates(history, excluded, genres, groups, preference, reserved=reserved)
            pick = self._choose(eligible, history, target, feedback, genres, sequence=True, preference=preference)
            if pick is None and genres.pinned:
                return self._catalog_pick(history, target, feedback, genres, excluded, sequence=True,
                                          preference=preference)
            return pick
        if self.cluster_members:
            excluded = set(excluded) | {t['key'] for t in history}
            observed = current or (history[-1] if history else None)
            destination = observed if self.tuning['theme'] == 1 else target or observed
            context = self.cluster_for(destination) if destination else next(iter(self.pools))
            genres = GenrePolicy(self.tuning['theme'], history, current=current, axes=self.axes)
            return self._group_pick(context, history, target, feedback, genres, excluded, sequence=True,
                                    anchor_track=destination)
        genres = GenrePolicy(self.tuning["theme"], history, current=current, axes=self.axes)
        excluded = set(excluded) | {t["key"] for t in history}
        if genres.pinned or genres.breadth == 1:
            return self._genre_pick(history, target, feedback, genres, excluded, sequence=True)
        context = self._context(history)
        destination = self.cluster_for(target) if target else context
        # The middle follows nearby track groups. The eclectic side adds genre contrast.
        modes = [destination] if self.tuning["theme"] > .8 else list(dict.fromkeys((context, destination)))
        if genres.breadth:
            modes += [mid for mid in self._genre_modes(genres, excluded) if mid not in modes][:2]
        modes = list(dict.fromkeys(modes))
        order = modes + [mid for mid in self._neighbours(context) if mid not in modes]
        eligible, local = [], []
        wanted = radio_rotation.next_kind(history, self.tuning['comfort'])
        checked = set()
        for index, mid in enumerate(order[:GENRE_POOL_LIMIT], 1):
            checked.add(mid)
            eligible.extend(t for t in self._load(mid) if not track_excluded(t, excluded))
            if index < len(modes):
                continue
            tier = self._choice_tier(eligible, history, target, genres)
            if not any(radio_rotation.artist_gap(t, history) > radio_rotation.ARTIST_GAP
                       and self.fits(t, target) for t in tier):
                continue
            local = local or list(eligible)
            self._rotation_facts(tier)
            if any(t['_radio_rotation'] == wanted for t in tier):
                return self._choose(eligible, history, target, feedback, genres, sequence=True)
        pick = self._choose(local or eligible, history, target, feedback, genres, sequence=True)
        if pick is not None:
            return pick
        # Widen past the initial four groups if none yielded an eligible track.
        non_empty = 0
        widened = []
        for mid in self.pools:
            if mid in checked:
                continue
            found = [t for t in self._load(mid) if not track_excluded(t, excluded)]
            if not found:
                continue
            widened.extend(found)
            non_empty += 1
            if non_empty >= GENRE_POOL_LIMIT:
                break
        return self._choose(widened, history, target, feedback, genres, sequence=True)

    def next_track(self, history, *, excluded=(), target=None, feedback=None, current=None,
                   destination=(), recipe=None, policy='source', mix_position=None, reserved=(),
                   hard_excluded=None, allow_relax=True, replay_history=None):
        if self.modes or self.tuning['theme'] != .5:
            self._load_taxonomy()
        # Callers supply the persisted destination facts on fresh and resumed
        # sessions. Keep today's exact-source exclusion contract explicit.
        if policy != 'source':
            raise ValueError('unsupported Radio membership policy')
        caller_excluded = set(excluded)
        full_excluded = caller_excluded | {video for _, video in destination if video}
        pick = self._primary_next_track(history, excluded=full_excluded, target=target, feedback=feedback,
                                        current=current, mix_position=mix_position, reserved=reserved)
        if pick is not None or not allow_relax:
            return pick
        return self._relaxed_pick(history, excluded=full_excluded | {t['key'] for t in history},
                                  hard_excluded=set(hard_excluded) if hard_excluded is not None else caller_excluded,
                                  target=target, feedback=feedback, current=current, mix_position=mix_position,
                                  sequence=True, replay_history=replay_history)

    def _primary_direction_anchor(self, history, other_anchors, *, excluded, feedback, mix_position):
        if (mix_position is not None and self.lazy_modes and self.cluster_members
                and self.prepared.generation is not None):
            excluded = set(excluded) | {t['key'] for t in [*history, *other_anchors]}
            return self._live_energy_pick(history, None, feedback, excluded, history[-1] if history else None,
                                          mix_position, (), other_anchors=other_anchors)
        preference = radio_intensity.preference(self.tuning['energy'], mix_position, history[-1] if history else None,
                                                rng=self.rng)
        if preference is not None:
            excluded = set(excluded) | {t['key'] for t in [*history, *other_anchors]}
            current = self._context(history)
            genres = GenrePolicy(self.tuning['theme'], history + other_anchors,
                                 current=history[-1] if history else None, axes=self.axes)
            groups = self._intensity_group_order(current, genres, excluded)
            taken = {self.cluster_for(track) for track in other_anchors}
            if self.tuning['theme'] < 1:
                groups.sort(key=lambda mid: mid in taken)
            eligible = self._intensity_candidates(history, excluded, genres, groups, preference)
            pick = self._choose(eligible, history, None, feedback, genres, preference=preference)
            if pick is None and genres.pinned:
                return self._catalog_pick(history, None, feedback, genres, excluded, other_anchors=other_anchors,
                                          preference=preference)
            return pick
        if self.cluster_members:
            excluded = set(excluded) | {t['key'] for t in [*history, *other_anchors]}
            current = (self.cluster_for(history[-1]) if self.tuning['theme'] == 1 and history
                       else self._context(history))
            genres = GenrePolicy(self.tuning['theme'], history, axes=self.axes)
            return self._group_pick(current, history, None, feedback, genres, excluded, other_anchors=other_anchors,
                                    anchor_track=history[-1] if history else None)
        genres = GenrePolicy(self.tuning["theme"], history + other_anchors,
                             current=history[-1] if history else None, axes=self.axes)
        excluded = set(excluded) | {t["key"] for t in [*history, *other_anchors]}
        if genres.pinned or genres.breadth == 1:
            return self._genre_pick(history, None, feedback, genres, excluded)
        current = self._context(history)
        taken = {self.cluster_for(t) for t in other_anchors}
        # Apply the categorical preference before shortlisting nearby track groups.
        neighbours = sorted(self._neighbours(current), key=lambda mid: self._now(mid), reverse=True)
        # Alternatives take distinct local edges, without a farthest-song search.
        destinations = [mid for mid in neighbours if mid not in taken]
        if not destinations:
            destinations = [mid for mid in [current, *neighbours] if mid not in taken]
        if not destinations:
            destinations = [current, *neighbours]
        # Prefer distinct track groups while avoiding a repeat of an artist that just played.
        destinations += [mid for mid in [current, *neighbours] if mid not in destinations]
        eligible, checked = [], set()
        target = history[-1] if history and self.tuning["theme"] > .8 else None
        for mid in _bounded_track_groups(destinations, current):
            checked.add(mid)
            eligible += [t for t in self._load(mid) if not track_excluded(t, excluded)]
            if any(radio_rotation.artist_gap(t, history) > radio_rotation.ARTIST_GAP
                   and self.fits(t, target) for t in eligible):
                break
        pick = self._choose(eligible, history, target, feedback, genres)
        if pick is not None:
            return pick
        non_empty = 0
        widened = []
        for mid in self.pools:
            if mid in checked:
                continue
            found = [t for t in self._load(mid) if not track_excluded(t, excluded)]
            if not found:
                continue
            widened.extend(found)
            non_empty += 1
            if non_empty >= GENRE_POOL_LIMIT:
                break
        return self._choose(widened, history, target, feedback, genres)

    def direction_anchor(self, history, other_anchors, *, excluded=(), feedback=None, mix_position=None,
                         hard_excluded=None, allow_relax=True):
        if self.modes or self.tuning['theme'] != .5:
            self._load_taxonomy()
        caller_excluded = set(excluded)
        pick = self._primary_direction_anchor(history, other_anchors, excluded=caller_excluded,
                                              feedback=feedback, mix_position=mix_position)
        if pick is not None or not allow_relax:
            return pick
        full_excluded = caller_excluded | {t['key'] for t in [*history, *other_anchors]}
        return self._relaxed_pick(history, excluded=full_excluded,
                                  hard_excluded=set(hard_excluded) if hard_excluded is not None else caller_excluded,
                                  target=None, feedback=feedback, current=history[-1] if history else None,
                                  mix_position=mix_position, other_anchors=other_anchors, sequence=False)
