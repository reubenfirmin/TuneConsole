"""Worker-prepared intensity bands across complete On Air track group membership."""
import math
import random
from collections import defaultdict
from dataclasses import dataclass, replace
from functools import lru_cache

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.rec import musical_character, radio_rotation

VERSION = 4
RESOLUTION = 50
NEUTRAL = .5
END_WIDTH = .35


@lru_cache(maxsize=128)
def energy_window(share):
    """Anchor each end at 35% width and open linearly to the full range at Both."""
    # Round the inclusive boundary so a score exactly on it stays eligible.
    offset = round((share - NEUTRAL) * (1 - END_WIDTH) / NEUTRAL, 12)
    return (offset, 1.) if offset > 0 else (0., round(1 + offset, 12))


@dataclass(frozen=True)
class Preference:
    share: float
    full_on: bool
    band_ranks: tuple[int, ...]
    band_races: tuple[float, ...]
    previous: float | None = None

    def priority(self, value):
        if not permits(value, self.share):
            return math.inf
        if value is None:
            return 2 * (RESOLUTION + 1)  # Supported evidence comes first.
        rank = self.band_ranks[band(value)]
        if not self.full_on and self.share > NEUTRAL and self.previous is not None and value >= self.previous:
            rank += RESOLUTION + 1
        return rank


def _band_races(share, full_on, rng):
    """One weighted draw per song, shared by group probes and final selection.

    An exponential race samples bands without replacement. Removing empty or
    exhausted bands preserves the weighted distribution over those remaining.
    Band populations never affect their chance of selection. Cubing distance
    toward the requested end keeps moderate bands from dominating directional
    sessions while retaining a chance for every permitted band.
    """
    lower, upper = energy_window(share)
    half_band = .5 / RESOLUTION

    def race(index):
        left = max(lower, index / RESOLUTION - half_band)
        right = min(upper, index / RESOLUTION + half_band)
        midpoint = (left + right) / 2
        distance = midpoint - lower if full_on else upper - midpoint
        # A boundary band still has a finite chance; this floor is its half
        # width, not a minimum song score or a separate mood threshold.
        weight = max(half_band, distance) ** 3
        return -math.log1p(-rng.random()) / weight

    return tuple(race(index) for index in range(RESOLUTION + 1))


def _band_ranks(races):
    ranks = [0] * len(races)
    for rank, index in enumerate(sorted(range(len(races)), key=races.__getitem__)):
        ranks[index] = rank
    return tuple(ranks)


def permits(value, share):
    """Limit the opposite extreme, opening the full span at Both.

    The slider controls session composition, never a song's target/minimum
    score (#1346). 12% permits 0..0.506, Both permits 0..1, and 88% permits
    0.494..1. A Full On slot can still select a song below the slider value.
    These are ranges on the specialist engineering scale, not probabilities.
    Unknown evidence cannot establish that a song belongs in a Chill session.
    """
    if value is None:
        return share >= NEUTRAL
    lower, upper = energy_window(share)
    return lower <= value <= upper


def evidence(track):
    if '_radio_intensity' in track:
        return track['_radio_intensity']
    if 'intensity_evidence' in track:
        return track['intensity_evidence']
    return musical_character.intensity_evidence(track)[0]


def chill_evidence(track):
    if '_radio_chill' in track:
        return track['_radio_chill']
    if 'chill_evidence' in track:
        return track['chill_evidence']
    return musical_character.chill_evidence(track)


def allows(track, share):
    """Keep the raw strongest-axis veto separate from evidence of calmness."""
    value = evidence(track)
    if value is not None or share >= NEUTRAL:
        return permits(value, share)
    # Relax may be the only known specialist. It supplies positive evidence,
    # rather than treating missing Energize/Release as measured zeroes.
    calm = chill_evidence(track)
    return calm is not None and calm > 0


def selection_value(track, preference):
    """Rank Chill slots using confidence, preserving Both/Full On composition.

    Spread calm evidence over the whole permitted range. Clipping at the upper
    bound would collapse distinct Relax and Energize contrasts into one band.
    Raw intensity still controls eligibility, including scheduled lifts.
    """
    if preference is not None and preference.share < NEUTRAL and not preference.full_on:
        calm = chill_evidence(track)
        if calm is None:
            return None
        return energy_window(preference.share)[1] * (1 - calm)
    return evidence(track)


def track_priority(track, preference):
    if preference is None:
        return 0
    if not allows(track, preference.share):
        return math.inf
    value = selection_value(track, preference)
    return 2 * (RESOLUTION + 1) if value is None else preference.priority(value)


def preference(share, position, previous=None, *, rng=None):
    """Spread the requested share evenly through positions after Apply."""
    if position is None:
        if share == NEUTRAL:
            return None  # Default startup before the listener applies tuning.
        position = 0
    full_on = math.floor((position + 1) * share + .5) > math.floor(position * share + .5)
    score = evidence(previous or {})
    races = _band_races(share, full_on, rng or random)
    return Preference(share, full_on, _band_ranks(races), races, score)


def rested(preference, items, now):
    """Reduce a recently exhausted band's chance without banning its songs.

    One rested alternative keeps the band's ordinary chance. Additional songs
    do not increase its weight. Reuse the original draw through later probes.
    """
    if preference is None:
        return None
    weights = {}
    for item in items:
        value = selection_value(item, preference)
        if value is not None and allows(item, preference.share):
            index = band(value)
            weight = radio_rotation.rest_weight(item, now)
            weights[index] = max(weights.get(index, weight), weight)
    races = tuple(race / weights.get(index, 1) for index, race in enumerate(preference.band_races))
    return replace(preference, band_ranks=_band_ranks(races))


def priority(value, preference):
    return 0 if preference is None else preference.priority(value)


def band(value):
    return round(value * RESOLUTION)


def band_priority(value, preference):
    """Order a band by the slot's role in this mix."""
    if preference is None:
        return 0
    lower, upper = energy_window(preference.share)
    left, right = (value - .5) / RESOLUTION, (value + .5) / RESOLUTION
    if right < lower or left > upper:
        return math.inf
    return priority(min(upper, max(lower, value / RESOLUTION)), preference)


def narrow(items, preference):
    if not items or preference is None:
        return items
    ranked = [(track_priority(item, preference), item) for item in items]
    best = min(value for value, _ in ranked)
    if not math.isfinite(best):
        return []
    return [item for value, item in ranked if value == best]


def prepare(store, catalog, profiles, metadata):
    members = catalog.get('members') or {}
    missing = [key for keys in members.values() for key in keys if key not in profiles]
    profiles = {**profiles, **musical_character.load(store, missing)}
    keys = list(dict.fromkeys(key for keys in members.values() for key in keys))
    genres = {}
    for start in range(0, len(keys), 512):
        check_cancellable_work()
        genres.update(store.rec_query.track_genres(keys[start:start + 512]))
    catalog['intensity'] = intensity_bands(members, profiles, genres, metadata)


def intensity_bands(members, profiles, genres, metadata):
    """Plan bands from a captured membership, profile and genre snapshot."""
    clusters = {}
    for mid, keys in members.items():
        bands = defaultdict(lambda: defaultdict(list))
        for key in keys:
            value = musical_character.intensity({'musical': profiles.get(key)})
            label = genres.get(key) or metadata.get(key, {}).get('genre') or ''
            bands[str(band(value))][label].append(key)
        clusters[mid] = {band: dict(groups) for band, groups in bands.items()}
    return {'version': VERSION, 'profile_version': musical_character.VERSION, 'clusters': clusters}


def ordered_bands(bands, preference):
    """Only small band/genre headings are ranked on a control change."""
    rank = lambda value: band_priority(int(value), preference)
    for band in sorted(bands, key=rank):
        if math.isfinite(rank(band)):
            yield rank(band), bands[band]


def rank_prepared_track_groups(prepared, order, preference, criteria, *, limit, eclectic, contrast):
    """Rank eligible track groups by intensity bounds and optional genre contrast."""
    genre_allowed = criteria['genre_allowed']
    headings = prepared.intensity_headings()
    priorities = [band_priority(band, preference) for band in range(RESOLUTION + 1)]
    neutral = priority(NEUTRAL, preference)
    bounds = []
    for position, mid in enumerate(order):
        bands = headings.get(mid)
        lower = (min((priorities[band] for band, labels in bands.items() if any(map(genre_allowed, labels))),
                     default=None) if bands else neutral)
        if lower is not None and math.isfinite(lower):
            bounds.append((lower, position, mid))

    options = []
    cutoff = None
    for lower, position, mid in sorted(bounds):
        if cutoff and (lower > cutoff[0] or not eclectic and (lower, position) >= cutoff):
            break
        if mid in headings:
            tier, probe = prepared.intensity_pool(mid, preference, **criteria, limit=1,
                                                  max_priority=cutoff[0] if cutoff else None)
        else:
            # An unindexed track group keeps its bounded neutral path.
            probe = prepared.tracks('radio', mid, 'membership', allowed=criteria['allowed'],
                                    excluded=criteria['excluded'], used=criteria['used'], limit=1)
            tier = neutral
        if probe:
            options.append((tier, position, mid, probe[0]))
            if len(options) >= limit:
                options.sort()
                cutoff = options[limit - 1][:2]
    if eclectic and options and contrast is not None:
        best_fit = min(option[0] for option in options)
        options = [(priority, position, mid, prepared.contrast_witness(
            mid, preference, priority, witness, contrast=contrast, **criteria)
            if priority == best_fit else witness) for priority, position, mid, witness in options]
        options.sort(key=lambda option: (option[0], tuple(-value for value in contrast(option[3])),
                                         option[1]))
    else:
        options.sort()
    return options[:limit]
