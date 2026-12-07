"""Versioned, evidence-aware musical distance; independent of co-listening vectors.

The weights are hypotheses for shadow evaluation. Missing fields have no weight,
genre-derived priors never corroborate their own genre, and correlated character
classifiers share one bounded channel. No provider access or pool normalization.
"""
from dataclasses import dataclass
import hashlib
import math

import numpy as np

from yt_playlist.core.activity import check_stopping
from yt_playlist.rec import musical_profiles
from yt_playlist.util import genre_catalog, genre_map

POLICY = 'musical-neighbors-2/' + musical_profiles.VERSION
DIMENSIONS = musical_profiles.DIMENSIONS
CHANNELS = musical_profiles.CHANNELS
_DIMENSION_INDEX = {name: idx for idx, name in enumerate(DIMENSIONS)}
_TEMPO_INDEX = _DIMENSION_INDEX['tempo']
_CHANNEL_INDICES = tuple(tuple(_DIMENSION_INDEX[name] for name in channel) for channel in CHANNELS)
AUDIO_ONLY_SUPPORT = 3.
MAX_LIKENESS_RELATIONS = 64


@dataclass(frozen=True)
class Recording:
    key: str
    genre: str
    family: str
    year: int | None
    values: tuple
    support: tuple
    profile_version: str | None

    @property
    def known(self):
        return bool(self.genre or sum(max(self.support[index] for index in channel)
                                     for channel in _CHANNEL_INDICES) >= AUDIO_ONLY_SUPPORT)


@dataclass(frozen=True)
class LikenessRecording:
    """A recording and the independent relationship evidence available for it."""
    sound: Recording
    artist: int | str | None = None
    albums: frozenset = frozenset()
    playlists: frozenset = frozenset()
    # Only direct audio measurements are admitted by likeness_recording.
    measured_vibes: tuple = ()


@dataclass(frozen=True)
class LikenessScore:
    score: float
    support: float
    evidence: tuple[str, ...]


def likeness_recording(sound, *, artist=None, albums=(), playlists=(), vibe_fits=None):
    """Build a scored-pair input without admitting inherited Vibe predictions."""
    albums, playlists = frozenset(albums), frozenset(playlists)
    if max(len(albums), len(playlists), len(vibe_fits or {})) > MAX_LIKENESS_RELATIONS:
        raise ValueError('Likeness evidence exceeds bounded relationship inputs')
    vibes = []
    for name, fit in (vibe_fits or {}).items():
        if not isinstance(fit, dict) or fit.get('source') != 'audio_measurement':
            continue
        score = musical_profiles.number(fit.get('score'))
        support = musical_profiles.number(fit.get('support'))
        if score is not None and support is not None and support > 0:
            vibes.append((name, score, support))
    return LikenessRecording(sound, artist, albums, playlists, tuple(sorted(vibes)))


def _sound_likeness(left, right):
    """One vote per correlated musical channel, with half-time tempo tolerance."""
    left_values, left_support = left.values, left.support
    right_values, right_support = right.values, right.support
    weighted, total = 0., 0.
    for indices in _CHANNEL_INDICES:
        max_support = 0.
        support_sum = 0.
        score_sum = 0.
        for index in indices:
            s_l = left_support[index]
            s_r = right_support[index]
            support = s_l if s_l < s_r else s_r
            if support <= 0:
                continue
            if index == _TEMPO_INDEX:
                a, b = 30 + 270 * left_values[index], 30 + 270 * right_values[index]
                ratio = abs(math.log2(a / b))
                gap = min(ratio, abs(ratio - 1), abs(ratio - 2))
            else:
                gap = abs(left_values[index] - right_values[index])
            obs = 1. - 2. * (1. if gap > 1. else gap)
            if obs > 0.:
                score_sum += obs * support
            support_sum += support
            if support > max_support:
                max_support = support
        if support_sum:
            weighted += (score_sum / support_sum) * max_support
            total += max_support
    return (weighted / total, total) if total else (0., 0.)


def _vibe_likeness(left, right):
    if not left or not right:
        return 0., 0.
    # measured_vibes tuples are sorted by name; merge without allocating dicts.
    i = j = 0
    len_l, len_r = len(left), len(right)
    weighted = weight_sum = max_weight = 0.
    while i < len_l and j < len_r:
        name_l, score_l, sup_l = left[i]
        name_r, score_r, sup_r = right[j]
        if name_l == name_r:
            weight = sup_l if sup_l < sup_r else sup_r
            score = score_l if score_l < score_r else score_r
            weighted += score * weight
            weight_sum += weight
            if weight > max_weight:
                max_weight = weight
            i += 1
            j += 1
        elif name_l < name_r:
            i += 1
        else:
            j += 1
    if not weight_sum:
        return 0., 0.
    # Both recordings fitting a Vibe is positive evidence. Two equally low fits
    # do not assert that they sound alike.
    return weighted / weight_sum, max_weight


def likeness_pair(left, right):
    """Return relative likeness, support and the evidence that contributed.

    The numeric weights are engineering priors for the sparse neighbor stage.
    A weakly supported high score is a proposal, not a confirmed group move.
    """
    if left.sound.key == right.sound.key:
        return LikenessScore(1., 1., ('same_recording',))
    weighted, total, signals = 0., 0., []
    if left.sound.genre and right.sound.genre:
        style = (.6 if left.sound.genre == right.sound.genre else
                 .45 if left.sound.family == right.sound.family else .2)
        weighted += style * .25
        total += .25
        signals.append('recognized_style')
    sound, sound_support = _sound_likeness(left.sound, right.sound)
    vibe, vibe_support = _vibe_likeness(left.measured_vibes, right.measured_vibes)
    if sound_support:
        signals.append('independent_sound')
    if vibe_support:
        signals.append('measured_vibe')
    if sound_support or vibe_support:
        # Audio measurements and Vibe fits can stem from the same recording
        # excerpt. Compare both, but charge at most one channel of support.
        audio_score = ((sound * sound_support + vibe * vibe_support)
                       / (sound_support + vibe_support))
        audio_weight = min(1.2, max(sound_support / 2, vibe_support * .35))
        weighted += audio_score * audio_weight
        total += audio_weight
    context = []
    same_artist = left.artist is not None and left.artist == right.artist
    if same_artist:
        context.append((.68, .25, 'artist'))
    if left.albums & right.albums:
        # A release can be a many-artist compilation; album co-membership on
        # its own is weaker than two recordings by the same canonical artist.
        context.append((.82, .35, 'album') if same_artist else (.55, .18, 'album'))
    if left.playlists & right.playlists:
        context.append((.62, .20, 'playlist'))
    if context:
        score, weight, _name = max(context, key=lambda item: item[1])
        weighted += score * weight
        total += weight
        signals.extend(name for _score, _weight, name in context)
    if not total:
        return LikenessScore(0., 0., ())
    score = weighted / total
    if left.sound.year and right.sound.year:
        score -= .05 * min(1., abs(left.sound.year - right.sound.year) / 25)
        signals.append('era')
    return LikenessScore(max(0., min(.995, score)), min(1., total), tuple(signals))


def likeness_pairs(recordings, row, others):
    """Score an admitted candidate batch; neighbor retrieval owns its bound."""
    if len(others) > 512:
        raise ValueError('Likeness pair batch exceeds 512 candidates')
    left = recordings[row]
    return [likeness_pair(left, recordings[other]) for other in others]


def recording(key, features, profile=None, *, genre_axes=None):
    raw_genre = features.get('genre') or ''
    if genre_axes is not None:
        family, genre = genre_axes.get(raw_genre, ('', None))
        genre = genre or ''
    else:
        genre = genre_catalog.canonical_name(raw_genre)
        # Unrecognized provider tags cannot establish a musical relationship.
        if genre_catalog.normalize(genre) not in genre_catalog.catalog()[1]:
            genre = ''
        family = genre_map.family(genre) if genre else ''
    dimensions = (profile or {}).get('dimensions') or {}
    values, support = [], []
    for name in DIMENSIONS:
        dimension = dimensions.get(name, {})
        value = musical_profiles.number(dimension.get('value'))
        weight = musical_profiles.number(dimension.get('support')) or 0
        if value is None or not musical_profiles.independent(dimension):
            value, weight = 0., 0.
        if dimension.get('conflict'):
            weight *= .5
        values.append(value)
        support.append(weight)
    raw_year = str(features.get('year') or '')[:4]
    year = int(raw_year) if raw_year.isdigit() and 1900 <= int(raw_year) <= 2100 else None
    return Recording(key, genre, family if genre else '', year,
                     tuple(values), tuple(support), (profile or {}).get('version'))


class Similarity:
    def __init__(self, recordings, *, style_weight=1., audio_cap=.8, era_penalty=0.):
        self.recordings = recordings
        self.style_weight, self.audio_cap, self.era_penalty = style_weight, audio_cap, era_penalty
        self.values = np.array([r.values for r in recordings], dtype=np.float32).reshape(-1, len(DIMENSIONS))
        self.support = np.array([r.support for r in recordings], dtype=np.float32).reshape(self.values.shape)
        self.genres = np.array([r.genre for r in recordings])
        self.families = np.array([r.family for r in recordings])
        self.years = np.array([r.year or 0 for r in recordings])

    def pairs(self, row, others):
        """One bounded batch against a row or aligned rows; return score and shared support."""
        others = np.asarray(others, dtype=int)
        shared = np.minimum(self.support[row], self.support[others])
        gap = np.abs(self.values[row] - self.values[others])
        tempo = _TEMPO_INDEX
        a, b = 30 + 270 * self.values[row, tempo], 30 + 270 * self.values[others, tempo]
        # 70 and 140 BPM can describe the same pulse. Do not claim a precise tempo distinction.
        ratio = np.abs(np.log2(a / b))
        gap[:, tempo] = np.minimum.reduce([ratio, np.abs(ratio - 1), np.abs(ratio - 2)])
        scores, weights = [], []
        for indices in _CHANNEL_INDICES:
            w = shared[:, indices]
            total = w.sum(axis=1)
            scores.append(((1 - np.minimum(1, gap[:, indices] * 2)) * w).sum(axis=1)
                          / np.maximum(total, 1e-9))
            # One correlated channel cannot become four independent votes.
            weights.append(w.max(axis=1))
        weights = np.stack(weights, axis=1)
        audio_support = weights.sum(axis=1)
        audio = (np.stack(scores, axis=1) * weights).sum(axis=1) / np.maximum(audio_support, 1e-9)
        style_known = (self.genres[row] != '') & (self.genres[others] != '')
        style = np.where(self.genres[row] == self.genres[others], 1.,
                         np.where(self.families[row] == self.families[others], .68, .05))
        style_weight = style_known.astype(np.float32) * self.style_weight
        audio_weight = np.minimum(self.audio_cap, audio_support / 2)
        weight = style_weight + audio_weight
        score = (style * style_weight + audio * audio_weight) / np.maximum(weight, 1e-9)
        # Secondary era can refine a musical match, never establish one.
        dated = (self.years[row] != 0) & (self.years[others] != 0)
        score -= np.where(dated, np.minimum(1, np.abs(self.years[row] - self.years[others]) / 20) * self.era_penalty, 0)
        enough = style_known | (audio_support >= AUDIO_ONLY_SUPPORT)
        support = np.where(enough, np.maximum(style_known * .7, np.minimum(1, audio_support / 3)), 0)
        return np.clip(np.where(enough, score, 0), 0, 1), support

    def projection(self):
        """Only a proposal for recursive baselines; final split gates use the shared metric."""
        genres = sorted(set(self.genres) - {''})
        columns = np.zeros((len(self.recordings), len(genres) + len(DIMENSIONS)), dtype=np.float32)
        lookup = {name: i for i, name in enumerate(genres)}
        for i, r in enumerate(self.recordings):
            if r.genre:
                columns[i, lookup[r.genre]] = np.sqrt(self.style_weight)
        columns[:, len(genres):] = (self.values - .5) * np.sqrt(self.support) * .5 * np.sqrt(self.audio_cap / .8)
        norms = np.linalg.norm(columns, axis=1, keepdims=True)
        return columns / np.maximum(norms, 1e-9)


def _sample(bucket, row, limit, keys):
    """Keyed circular samples stay bounded even for a library with one dominant genre."""
    if len(bucket) <= limit:
        return bucket
    start = int.from_bytes(hashlib.sha256(keys[row].encode()).digest()[:8]) % len(bucket)
    stride = max(1, len(bucket) // limit)
    return [bucket[(start + i * stride) % len(bucket)] for i in range(limit)]


def graph(recordings, *, neighbors=16, candidates=128, minimum=.52, **weights):
    """Sparse candidate retrieval and exact supported edge weights; O(n * candidates) storage.

    Inverted style/family postings provide continuity; nearest supported scalar
    observations find cross-style audio candidates. Candidate retrieval is approximate
    and is explicitly measured by the offline harness, not claimed as exact k-NN.
    """
    metric = Similarity(recordings, **weights)
    keys = [r.key for r in recordings]
    postings = {}
    for i, r in enumerate(recordings):
        for token in (('style', r.genre), ('family', r.family)):
            if token[1]:
                postings.setdefault(token, []).append(i)
    ordered = []
    positions = []
    for dim in range(len(DIMENSIONS)):
        rows = np.flatnonzero(metric.support[:, dim] > 0)
        rows = rows[np.argsort(metric.values[rows, dim], kind='stable')]
        ordered.append(rows)
        positions.append({int(row): index for index, row in enumerate(rows)})
    edges = {}
    for row, r in enumerate(recordings):
        check_stopping()
        if not r.known:
            continue
        pool = set()
        for token in (('style', r.genre), ('family', r.family)):
            pool.update(_sample(postings.get(token, []), row, candidates // 3, keys))
        for dim in range(len(DIMENSIONS)):
            position = positions[dim].get(row)
            if position is not None:
                pool.update(map(int, ordered[dim][max(0, position - 5):position + 6]))
        pool.discard(row)
        others = sorted(pool)[:candidates]
        scores, support = metric.pairs(row, others)
        order = list(map(int, np.argsort(-scores, kind='stable')))
        # Keep a few supported cross-style links so a large style cannot hide
        # every weaker link to its broad musical area behind sixteen exact ties.
        cross = [i for i in order if recordings[others[i]].genre != r.genre][:max(1, neighbors // 4)]
        chosen = list(dict.fromkeys(order[:neighbors - len(cross)] + cross))
        for index in chosen:
            if scores[index] < minimum or support[index] == 0:
                continue
            other = others[int(index)]
            pair = tuple(sorted((row, other)))
            edges[pair] = (float(scores[index]), float(support[index]))
    return metric, [(a, b, weight, support) for (a, b), (weight, support) in sorted(edges.items())]
