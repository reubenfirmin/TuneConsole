"""Load and retain the musical facts shared by On Air selection and streams.

The recommendation worker owns group discovery, taste scoring and prepared pools.
Track vectors are fetched by key for selected candidates without rebuilding
any model. The current-listening layer is sampled by a background worker and
cached; playback picks and status polls never load the library embedding matrix.
"""
from contextlib import nullcontext
from copy import copy, deepcopy
import logging
import random

import numpy as np

from yt_playlist.core.work_diagnostics import work_span
from yt_playlist.rec import (group_learning, musical_character, rec_params,
                             radio_catalog, radio_intensity, radio_intensity_pools,
                             radio_ranking, radio_rotation, radio_seed_offers,
                             radio_tuning, score_weights, radio_selection, vector_math)
from yt_playlist.rec.radio_candidate_inputs import prepared_inputs
from yt_playlist.rec.radio_genres import GenrePolicy
from yt_playlist.rec.radio_identity import excluded as track_excluded
from yt_playlist.rec.radio_ranking import GENRE_POOL_LIMIT
from yt_playlist.rec.radio_streams import StreamPlanner
from yt_playlist.rec.radio_startup import allowed_seed, recurring_context
from yt_playlist.rec.stored_radio import initial_pool as _initial_pool, LOOKAHEAD as CLUSTER_POOL_LIMIT
from yt_playlist.repos import live_group_queries
from yt_playlist.util import genre_map

NEIGHBOUR_COUNT = 4
GAP_EXPLORATION_INTERVAL = 12
logger = logging.getLogger(__name__)


_unit = vector_math.unit
_cosine = vector_math.cosine


class RadioCandidates:
    @work_span("radio: load prepared track group pools")
    def __init__(self, store, now, tuning=None, *, now_source=None, initial_queue=False):
        self.store = store
        self.streams = StreamPlanner(self)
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
        plan.streams = StreamPlanner(plan)
        plan.configure(values)
        plan.prepared = self.prepared.for_tuning(plan.tuning['comfort'])
        plan.rng = random.Random()
        plan.rng.setstate(self.rng.getstate())
        plan.by_key, plan.by_video = dict(self.by_key), dict(self.by_video)
        plan.membership, plan.neighbours = dict(self.membership), dict(self.neighbours)
        plan.vectors, plan.vector_reads = dict(self.vectors), set(self.vector_reads)
        plan.affinities = dict(self.affinities)
        plan.tracks, plan.index = list(self.tracks), dict(self.index)
        plan._tuning_read = bool(self.lazy_modes and self.cluster_members)
        plan._scoped_axes = plan._tuning_read or self._scoped_axes
        if plan.tuning['comfort'] == self.tuning['comfort']:
            plan.loaded, plan.rotated = set(self.loaded), set(self.rotated)
            plan.catalog_pools = {k: list(v) for k, v in self.catalog_pools.items()}
            plan.intensity_pools = {k: list(v) for k, v in self.intensity_pools.items()}
            plan.pools = {mode: [dict(t) for t in pool] for mode, pool in self.pools.items()}
            plan.prior = {mode: dict(scores) for mode, scores in self.prior.items()}
            plan.axes = dict(self.axes)
        else:
            plan.loaded, plan.rotated = set(), set()
            plan.catalog_pools, plan.intensity_pools = {}, {}
            plan.pools = {mode: [] if mode in self.lazy_modes else [dict(t) for t in pool]
                          for mode, pool in self.pools.items()}
            plan.prior = {mode: dict(scores) for mode, scores in self.prior.items()
                          if mode not in self.lazy_modes}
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
        return radio_intensity_pools.fresh_reserve(self, excluded, used, genres)

    def _rotation_group_tracks(self, eligible, history, order, *, prefetched=False):
        """Prefer tracks from a nearby group supplying the due category within the same fit tier."""
        return radio_intensity_pools.rotation_group_tracks(
            self, eligible, history, order, prefetched=prefetched,
        )

    def _ordered_track_groups(self, current):
        """Themed starts inside its current leaf; its genre pin governs fallback."""
        return radio_intensity_pools.ordered_track_groups(
            self, current, neighbour_count=NEIGHBOUR_COUNT,
        )

    def _intensity_group_order(self, current, genres, excluded):
        return radio_intensity_pools.intensity_group_order(self, current, genres, excluded)

    def _intensity_candidates(self, history, excluded, genres, group_order, preference, *, reserved=()):
        """Compare prepared fit across track groups before hydrating at most four pools."""
        return radio_intensity_pools.intensity_candidates(
            self, history, excluded, genres, group_order, preference, reserved=reserved,
        )

    def _stored_intensity_candidates(self, history, excluded, genres, group_order, preference, *,
                                     heads=False, reserved=()):
        return radio_intensity_pools.stored_intensity_candidates(
            self, history, excluded, genres, group_order, preference,
            heads=heads, reserved=reserved,
        )

    def _cache_intensity_pool(self, token, pool):
        return radio_intensity_pools.cache_intensity_pool(self, token, pool)

    def _selection_tier(self, eligible, history, excluded, genres, used, order, preference, reserved):
        return radio_intensity_pools.selection_tier(
            self, eligible, history, excluded, genres, used, order, preference, reserved,
        )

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
                    prior = score_weights.group_prior(store, self.group_head, now)
                    recent = None
                posterior, gain = prior
                allocation = group_learning.current_allocation(store, self.group_head, now, prior=prior, recent=recent)
                return ({version: posterior[group['group_id']] for version, group in self.modes.items()
                         if group['group_id'] in posterior and gain},
                        gain if posterior else 0., now, {version: allocation.get(group['group_id'], 0.)
                                    for version, group in self.modes.items()})
            posterior, gain = score_weights.mode_prior(store, now) if self.modes else (None, 0.)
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
        def current(reader):
            blocked, muted = self.inputs.exclusions(reader, self.eligibility_at)
            collections = (*self.pools.values(), *self.catalog_pools.values(),
                           *self.intensity_pools.values(), self.by_key.values())
            keys = {track['key'] for pool in collections for track in pool if track.get('recording_id')}
            return blocked | reader.radio_catalog.withdrawn(keys), muted

        if getattr(getattr(self, 'prepared', None), 'current_reader', None) is not None:
            self.blocked, self.muted = self.prepared.planning_fact('radio-exclusions',
                lambda: current(self.read_store))
        else:
            with self.inputs.read_view() as reader:
                self.blocked, self.muted = current(reader)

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
        score_tracks = [track for track in tracks if '_radio_catalog_score' not in track]
        scores = self.prepared.track_facts('scores', [track['key'] for track in score_tracks],
                                           self.read_store.radio_catalog.membership_scores)
        for track in score_tracks:
            track['_radio_catalog_score'] = scores.get(track['key']) or 0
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

    def in_intensity_range(self, track):
        return radio_intensity.allows(track, self.tuning['energy'])

    def version_policy(self):
        """All stream choices in one planning pass use the same recording links."""
        query = getattr(getattr(self.read_store, 'tracks', None), 'version_policy', None)
        return self.prepared.planning_fact('radio-version-policy',
            lambda: query() if callable(query) else None)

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

    def gap_pick(self, history, *, excluded=(), mix_position=None):
        """Give an unconnected Library recording an occasional listening opportunity."""
        return radio_seed_offers.gap_pick(
            self, history, excluded=excluded, mix_position=mix_position,
            interval=GAP_EXPLORATION_INTERVAL,
        )

    def _live_group(self, track):
        if not track or not self.group_head or not self.modes or track.get('_radio_fresh'):
            return None
        reader = self.read_store
        if getattr(reader, 'conn', None) is None:
            return None
        return live_group_queries.member_keys(reader.conn, [track['key']]).get(track['key'])

    def _live_group_pool(self, group, history, excluded, *, genres=None, limit=CLUSTER_POOL_LIMIT):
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

    def _themed_pool(self, label, genres, excluded, used):
        """Refill an exhausted genre from the catalog with current suppressions."""
        return radio_seed_offers.themed_pool(self, label, genres, excluded, used)

    def _fallback_catalog_pool(self, excluded, used, genres):
        return radio_seed_offers.fallback_catalog_pool(self, excluded, used, genres)

    def startup_tracks(self, history, count):
        """Fill the initial queue from one shortlist per visited prepared group."""
        return radio_seed_offers.startup_tracks(self, history, count)

    @property
    def prepared_streams(self):
        return (bool(self.lazy_modes and self.cluster_members)
                and self.tuning['theme'] == self.tuning['energy'] == .5)

    def continuation_groups(self, group):
        return (group, *self._neighbours(group))

    @property
    def can_route_streams(self):
        return len(self.cluster_members) > NEIGHBOUR_COUNT + 1

    def recurring_now(self, decision, now, history=(), started_at=None, *, observed_plays=0):
        return recurring_context(self.read_store, now, decision, None, self.axes,
                                 self.tuning, history, started_at, observed_plays=observed_plays)

    def seed_offer(self, n=16):
        """Spread the art grid across prepared regions with bounded sparse-pool hydration."""
        with self.prepared.planning_read():
            return self._seed_offer(n)

    def _seed_offer(self, n):
        return radio_seed_offers.seed_offer(self, n)

    def _recurring_group_scores(self, groups, recurring):
        return radio_seed_offers.recurring_group_scores(self, groups, recurring)

    def _seed_priority(self, mid):
        return radio_seed_offers.seed_priority(self, mid)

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
        pick = radio_selection.primary_next_track(
            self, history, excluded=full_excluded, target=target, feedback=feedback,
            current=current, mix_position=mix_position, reserved=reserved)
        if pick is not None or not allow_relax:
            return pick
        return radio_selection.relaxed_pick(
            self, history, excluded=full_excluded | {t['key'] for t in history},
            hard_excluded=set(hard_excluded) if hard_excluded is not None else caller_excluded,
            target=target, feedback=feedback, current=current, mix_position=mix_position,
            sequence=True, replay_history=replay_history)

    def direction_anchor(self, history, other_anchors, *, excluded=(), feedback=None, mix_position=None,
                         hard_excluded=None, allow_relax=True):
        if self.modes or self.tuning['theme'] != .5:
            self._load_taxonomy()
        caller_excluded = set(excluded)
        pick = radio_selection.primary_direction_anchor(
            self, history, other_anchors, excluded=caller_excluded, feedback=feedback, mix_position=mix_position)
        if pick is not None or not allow_relax:
            return pick
        full_excluded = caller_excluded | {t['key'] for t in [*history, *other_anchors]}
        return radio_selection.relaxed_pick(
            self, history, excluded=full_excluded,
            hard_excluded=set(hard_excluded) if hard_excluded is not None else caller_excluded,
            target=None, feedback=feedback, current=history[-1] if history else None,
            mix_position=mix_position, other_anchors=other_anchors, sequence=False)
