"""Read current recommendations for each On Air planning pass."""
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from copy import copy, deepcopy
from itertools import islice, zip_longest
import hashlib
import math

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.rec import radio_intensity, radio_rotation, vibe_intensity
from yt_playlist.rec.radio_identity import excluded as track_excluded

ROTATION_RESERVE = 384
LOOKAHEAD = 96
HOME_LANES = ('wheelhouse', 'explore', 'comfort', 'temporal', 'fresh')
_planning_read = ContextVar('radio_planning_read', default=None)


def _cached(cache, key, load, limit):
    if key not in cache:
        cache[key] = load()
        if len(cache) > limit:
            cache.popitem(last=False)
    cache.move_to_end(key)
    return cache[key]


def initial_pool(bucket, mid, blocked, muted, comfort):
    """Interleave prepared lanes into the bounded live discovery reserve."""
    names = HOME_LANES
    pool, seen = [], set()
    for group in zip_longest(*(bucket.get(name, []) for name in names)):
        for name, item in zip(names, group):
            if not item or item['key'] in seen or item['key'] in blocked:
                continue
            if (item.get('artist') or '').casefold() in muted:
                continue
            pool.append({**item, '_radio_fresh': name == 'fresh',
                         '_radio_comfort': name == 'comfort', '_radio_mode': mid})
            seen.add(item['key'])
    fresh = [track for track in pool if track.get('_radio_fresh')]
    familiar = [track for track in pool if not track.get('_radio_fresh')]
    quota = round(LOOKAHEAD * .85 * (1 - comfort))
    reserve = fresh[:quota] + familiar[:LOOKAHEAD - min(quota, len(fresh))]
    used = {track['key'] for track in reserve}
    return (reserve + [track for track in pool if track['key'] not in used])[:LOOKAHEAD]


class PreparedRadio:
    def __init__(self, store, at):
        self.store = store
        self.rotation_seed = str(at)
        self.comfort = .5
        self.member_counts = {}
        self.rotation_cursors = {}

    def close(self):
        self.rotation_cursors.clear()

    def for_tuning(self, comfort):
        reader = copy(self)
        reader.comfort = comfort
        reader.rotation_cursors = dict(self.rotation_cursors)
        return reader

    @property
    def fresh_surface(self):
        def current():
            with self._reader() as reader:
                return 'fresh' if reader.recommendations.pool('fresh', 'all', 'fresh') else 'home'
        return self.planning_fact('fresh-surface', current)

    @property
    def has_intensity(self):
        return bool(self.intensity_headings())

    def _reader(self):
        if self.current_reader is not None:
            return nullcontext(self.current_reader)
        return nullcontext(self.store) if getattr(self.store, '_read_only', False) else self.store.read_view()

    @property
    def current_reader(self):
        scope = _planning_read.get()
        return scope['reader'] if scope is not None and scope['owner'] is self else None

    @contextmanager
    def planning_read(self):
        """Reuse bounded pages only within one committed-data planning pass.

        Every subsequent pass rehydrates current catalog/genre meanings. The
        context stays local to its thread/task; concurrent candidate readers
        cannot borrow its connection or retain its cache after it closes.
        """
        if self.current_reader is not None:
            yield
            return
        with (nullcontext(self.store) if getattr(self.store, '_read_only', False)
              else self.store.read_view(pinned=True, seconds=None)) as reader:
            with reader.recommendations.planning_read():
                token = _planning_read.set(dict(owner=self, reader=reader, pages=OrderedDict(),
                                               headings=OrderedDict(), axes=OrderedDict(), facts={}))
                try:
                    yield
                finally:
                    _planning_read.reset(token)

    def _cached_read(self, name, key, load, limit):
        scope = _planning_read.get()
        if scope is None or scope['owner'] is not self:
            return load()
        return _cached(scope[name], key, load, limit)

    def planning_fact(self, key, load):
        """Share snapshot facts, never history-dependent rankings, across streams."""
        scope = _planning_read.get()
        if scope is None or scope['owner'] is not self:
            return load()
        if key not in scope['facts']:
            scope['facts'][key] = load()
        return scope['facts'][key]

    def track_facts(self, name, keys, load):
        """Batch point reads once per recording in this planning snapshot."""
        keys = tuple(dict.fromkeys(keys))
        if self.current_reader is None:
            return load(keys)
        cache = self.planning_fact(name, OrderedDict)
        missing = list(dict.fromkeys(key for key in keys if key not in cache))
        loaded = load(missing) if missing else {}
        for key in missing:
            cache[key] = loaded.get(key)
        result = {key: cache[key] for key in keys if cache[key] is not None}
        while len(cache) > 8192:
            cache.popitem(last=False)
        return result

    def genre_axes(self, label):
        with self._reader() as reader:
            return self._cached_read('axes', label,
                lambda: reader.genres.feature_axes([label]).get(label, (None, None)), 512)

    def tuning_ranks(self, purpose, *, energy, include_fresh=False, pinned_genre=None, maximum_duration=None):
        surface = self.fresh_surface if purpose == 'fresh' else 'radio'
        with self._reader() as reader:
            intensity = None
            if energy:
                intensity = vibe_intensity.SOURCES
            fresh_surface = self.fresh_surface if include_fresh else None
            return self.planning_fact(('tuning-ranks', purpose, energy, include_fresh, pinned_genre, maximum_duration),
                lambda: reader.radio_catalog.tuning_ranks(
                    surface, purpose, intensity=intensity,
                    fresh_surface=fresh_surface, pinned_genre=pinned_genre,
                    maximum_duration=maximum_duration))

    def hydrate_tuning_ranks(self, rows):
        with self._reader() as reader:
            return reader.recommendations.hydrate_radio_ranks(rows)

    def tracks(self, surface, mode, purpose, *, allowed, excluded=(), used=(), limit=LOOKAHEAD,
               band=None, genres=None, reader=None, include_display=True, unheard_discoveries=False,
               sample_membership=True, prepare_page=None):
        """Read a pool once, then select eligible recordings in memory."""
        if type(limit) is not int or not 1 <= limit <= LOOKAHEAD:
            raise ValueError('Invalid Radio lookahead limit')
        membership = surface == 'radio' and purpose == 'membership'
        group = mode if membership and mode is not None else None
        pool_mode = 'all' if membership else mode
        rotate = sample_membership and membership and limit > 1
        # Rotation samples a reserve; the database read has no paging cutoff.
        budget = ROTATION_RESERVE if rotate else limit
        result, start, seen = [], -1, set(used)
        with (nullcontext(reader) if reader is not None else self._reader()) as current:
            def finish():
                selected = result
                if rotate:
                    keys = [track['key'] for track in result]
                    facts = self.track_facts('rotation', keys, current.radio_catalog.rotation_facts)
                    for track in result:
                        track.update(radio_rotation.metadata(facts.get(track['key'])))
                    selected = radio_rotation.reserve(result, limit, self.comfort)
                # The rotation reserve can be much larger than the visible
                # lookahead. Detach nested metadata only for issued choices.
                selected = [deepcopy(track) for track in selected]
                if include_display and selected:
                    current.recommendations.explain_candidates((surface, pool_mode, purpose), selected)
                return selected

            pool = self._cached_read('headings', (surface, pool_mode, purpose), lambda: current.recommendations.pool(
                surface, pool_mode, purpose), 128)
            count = pool['eligible_count'] if pool else 0
            if not count:
                return []
            if sample_membership and membership:
                if (self.member_counts.get(group, 0) if group is not None else count) > LOOKAHEAD:
                    token = repr((self.rotation_seed, mode, band, genres)).encode()
                    start = int.from_bytes(hashlib.sha256(token).digest()[:8]) % count - 1
                    if rotate:
                        start = self.rotation_cursors.get((mode, band, tuple(genres or ())), start)
            key = (surface, mode, purpose, band, tuple(genres) if genres is not None else None)
            page = self._cached_read('pages', key, lambda: current.recommendations.candidate_page(
                surface, pool_mode, purpose, limit=count,
                band=band, genres=genres, group_key=group, include_display=False), 256)
            rows = page['tracks']
            if prepare_page is not None:
                prepare_page(current, rows)
            if unheard_discoveries:
                facts = self.track_facts('rotation', [track['key'] for track in rows],
                                         current.radio_catalog.rotation_facts)
                rows = [track for track in rows if radio_rotation.classify(facts.get(track['key'])) == 'new']
            ordered = ([track for track in rows if track['pool_rank'] > start] +
                       [track for track in rows if track['pool_rank'] <= start]) if start >= 0 else rows
            for row in ordered:
                check_cancellable_work()
                if rotate:
                    self.rotation_cursors[mode, band, tuple(genres or ())] = row['pool_rank']
                if row['key'] in seen or track_excluded(row, excluded) or not allowed(row):
                    continue
                # Rotation adds only top-level facts before choosing its reserve.
                track = dict(row)
                if membership:
                    track['_radio_catalog_score'] = track.get('score') or 0
                result.append(track)
                seen.add(track['key'])
                if len(result) == budget:
                    break
            return finish()

    def capture_inputs(self, reader, modes, blocked, muted, comfort):
        """Bind the current partition to the shared ranks for this session."""
        self.comfort = comfort
        repo = reader.recommendations
        members = reader.radio_catalog.grouped_pool_counts()
        self.member_counts = members
        result = {'_radio': {'members': members}}
        fresh_surface = 'fresh' if repo.pool('fresh', 'all', 'fresh') else 'home'
        eligible = members or reader.radio_catalog.grouped_pool_counts(home=True)
        if eligible:
            result['_lazy_modes'] = eligible.keys() & modes.keys()
            return result

        allowed = lambda track: track['key'] not in blocked and (track.get('artist') or '').casefold() not in muted
        result['all'] = {lane: self.tracks(surface, 'all', lane, reader=reader, allowed=allowed)
                         for lane, surface in (('fresh', fresh_surface), ('wheelhouse', 'home'))}
        return result

    def _home_lanes(self, reader, group, allowed):
        # The shared Catalog reserve includes the release-year candidates.
        lanes = ('wheelhouse', 'explore', 'comfort', 'fresh')
        selected = {lane: [] for lane in lanes}
        pools = [reader.recommendations.pool('home', 'all', lane) for lane in lanes]
        count = max((pool['eligible_count'] for pool in pools if pool), default=0)
        if not count:
            return selected
        pages = reader.recommendations.candidate_pages('home', [('all', lane, -1) for lane in lanes],
            limit=count, group_key=group, include_display=False)
        for lane, page in zip(lanes, pages, strict=True):
            check_cancellable_work()
            selected[lane] = list(islice((track for track in page['tracks'] if allowed(track)), LOOKAHEAD))
        return selected

    def initial_track_group_pool(self, mode, blocked, muted, comfort):
        allowed = lambda track: track['key'] not in blocked and (track.get('artist') or '').casefold() not in muted
        with self.planning_read():
            buckets = self._home_lanes(self.current_reader, mode, allowed)
            pool = initial_pool(buckets, mode, blocked, muted, comfort)
            # Only the tracks selected for the combined reserve need display
            # data. Lane flags are determined by the original ranked pools.
            for lane in HOME_LANES:
                tracks = [track for track in pool if track['lane'] == lane]
                if not tracks:
                    continue
                self.current_reader.recommendations.explain_candidates(('home', 'all', lane), tracks)
            return pool

    def positions(self, mode, keys):
        if not keys:
            return {}
        reader = self.current_reader if self.current_reader is not None else self.store
        return {key: row['rank'] for key, row in reader.recommendations.ranks(
            'radio', mode, 'ppr', keys).items()}

    def intensity_headings(self):
        def current():
            with self._reader() as reader:
                pool = reader.recommendations.pool('radio', 'all', 'membership')
                if not pool:
                    return {}
                return reader.radio_catalog.grouped_intensity_headings()
        return self.planning_fact('intensity-headings', current)

    def regions(self, mode, preference, genre_allowed, *, max_priority=None):
        """Order the current band headings before reading any member tracks."""
        bands = self.intensity_headings().get(mode, {})
        bounds = sorted((radio_intensity.band_priority(band, preference), band) for band in bands)
        for priority, band in bounds:
            if not math.isfinite(priority):
                break
            if max_priority is not None and priority > max_priority:
                break
            check_cancellable_work()
            for label in bands[band]:
                if genre_allowed(label):
                    yield priority, band, label

    def intensity_pool(self, mode, preference, *, allowed, genre_allowed, excluded, used,
                       limit=LOOKAHEAD, max_priority=None):
        if type(limit) is not int or not 1 <= limit <= LOOKAHEAD:
            raise ValueError('Invalid Radio intensity lookahead')
        result, priority = [], None
        for tier, band, genre in self.regions(mode, preference, genre_allowed, max_priority=max_priority):
            if priority is not None and tier > priority:
                break
            found = self.tracks('radio', mode, 'membership', band=band, genres=[genre], allowed=allowed,
                                excluded=excluded, used=used, limit=limit - len(result), include_display=False)
            if found:
                priority = tier
                result.extend(found)
            if len(result) == limit:
                break
        return priority, result

    def contrast_witness(self, mode, preference, priority, witness, *,
                         contrast, allowed, genre_allowed, excluded, used):
        """Find a better live genre in the best fit tier using prepared region headings."""
        best = contrast(witness)
        regions = self.regions(mode, preference, genre_allowed, max_priority=priority)
        choices = sorted(((contrast({'genre': label}), band, label)
                          for tier, band, label in regions if priority == tier),
                         key=lambda choice: choice[0], reverse=True)
        for rank, band, label in choices:
            if rank <= best:
                break
            found = self.tracks('radio', mode, 'membership', band=band, genres=[label],
                                allowed=lambda track: allowed(track) and contrast(track) > best,
                                excluded=excluded, used=used, limit=1, include_display=False)
            if found:
                witness = found[0]
                best = contrast(witness)
        return witness
