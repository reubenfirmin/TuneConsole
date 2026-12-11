"""Fit the established models privately and publish one coherent generation.

The worker owns scheduling. This module keeps full fits off the serving connection:
the SVD/SGNS objective, content encoder and artist model retain
their existing implementations. Requests keep using the last published generation.
"""
import hashlib
import json
import uuid
from dataclasses import dataclass, replace

import numpy as np

from yt_playlist.core.activity import check_stopping
from yt_playlist.repos.model_state import ArtistModelUpdate, RecordingModelUpdate
from yt_playlist.rec import artist_model, content_character, content_model, embedding_training as training
from yt_playlist.rec.vector_math import NORM_EPS
from yt_playlist.util import genre_catalog

ORPHAN_KNN_K = 10
ORPHAN_KNN_MIN_SIM = 0.50
_ORPHAN_BATCH = 256


class MemoryBudgetExceeded(RuntimeError):
    """A complete fit would exceed its admitted working-set estimate."""


class FitCache:
    """Bounded detached SVD/SGNS work retained across deferred publications.

    One worker owns this cache. Every lookup follows a fresh guarded input read;
    nothing in the cache can publish itself or bypass snapshot validation.
    """
    def __init__(self, memory_bytes=64 * 1024 * 1024):
        self.memory_bytes = memory_bytes
        self.entries = {}
        self.sizes = {}

    def vectors(self, kind, fingerprint, prepare):
        key = (kind, fingerprint)
        if key in self.entries:
            return self.entries[key]
        rows = prepare()
        size = sum(128 + len(identity.encode()) + len(blob) for identity, blob in rows)
        if size <= self.memory_bytes:
            while self.entries and (len(self.entries) >= 2 or sum(self.sizes.values()) + size > self.memory_bytes):
                oldest = next(iter(self.entries))
                del self.entries[oldest], self.sizes[oldest]
            self.entries[key], self.sizes[key] = rows, size
        return rows


def _check_fit_memory(baskets, dim, memory_bytes):
    if memory_bytes is None:
        return
    n = len({key for basket in baskets for key in basket})
    # Conservative nonzero bound for sparse co-occurrence/PPMI intermediates,
    # dense SVD sketches and detached basket storage. Check before multiplying
    # incidence matrices, where even one broad basket can become expensive.
    pairs = min(n * n, sum(len(basket) * (len(basket) - 1) for basket in baskets))
    estimated = pairs * 64 + n * (dim + 10) * 64 + sum(map(len, baskets)) * 128
    if estimated > memory_bytes:
        raise MemoryBudgetExceeded(f'Complete fit estimate {estimated} exceeds {memory_bytes} bytes')


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
        default=lambda value: hashlib.sha256(value).hexdigest() if isinstance(value, bytes)
                              else sorted(value)).encode()).hexdigest()


@dataclass(frozen=True)
class PreparationInputs:
    method: str
    dim: int
    baskets: list
    weights: dict | None
    recording_fit: str | None
    artist_fit: str | None
    content: object
    previous: dict
    discoveries: list
    axes: dict
    artist_profiles: dict
    artist_baskets: list
    track_count: int
    eligible_keys: frozenset = frozenset()


def _has_meaningful_content(content_inputs, key):
    """True when a recording has genre or audio/character evidence (never bare year-only)."""
    if content_inputs is None:
        return False
    genre = (content_inputs.content.get(key) or (None, None))[0]
    if genre:
        return True
    return bool(content_inputs.audio.get(key))


def _place_orphans(core_keys, core_matrix, orphan_candidates, content_rows):
    """Place eligible solo recordings into the fixed collaborative space via content-kNN centroid.

    Core SVD vectors remain untouched; only recordings without any collaborative basket that carry
    genre or audio/character content features are placed when close modeled neighbors exist.
    """
    if not core_keys or not orphan_candidates or not content_rows:
        return [(key, core_matrix[i].tobytes()) for i, key in enumerate(core_keys)]
    core_idx = {key: i for i, key in enumerate(core_keys)}
    wanted_orphans = set(orphan_candidates)
    anchor_core_indices = []
    anchor_vecs = []
    orphan_keys = []
    orphan_vecs = []
    for i, (key, blob) in enumerate(content_rows):
        if i % 512 == 0:
            check_stopping()
        if key in core_idx:
            anchor_core_indices.append(core_idx[key])
            anchor_vecs.append(np.frombuffer(blob, dtype=np.float32))
        elif key in wanted_orphans:
            orphan_keys.append(key)
            orphan_vecs.append(np.frombuffer(blob, dtype=np.float32))
    rows = [(key, core_matrix[i].tobytes()) for i, key in enumerate(core_keys)]
    if not anchor_vecs or not orphan_vecs:
        return rows
    anchor_mat = np.stack(anchor_vecs).astype(np.float32, copy=False)
    anchor_mat = anchor_mat / (np.linalg.norm(anchor_mat, axis=1, keepdims=True) + NORM_EPS)
    orphan_mat = np.stack(orphan_vecs).astype(np.float32, copy=False)
    orphan_mat = orphan_mat / (np.linalg.norm(orphan_mat, axis=1, keepdims=True) + NORM_EPS)
    anchor_core_arr = np.asarray(anchor_core_indices, dtype=np.int64)
    k = min(ORPHAN_KNN_K, len(anchor_core_indices))
    placed = []
    for start in range(0, len(orphan_keys), _ORPHAN_BATCH):
        check_stopping()
        sims = orphan_mat[start:start + _ORPHAN_BATCH] @ anchor_mat.T
        for offset in range(sims.shape[0]):
            row = sims[offset]
            if k < len(row):
                top = np.argpartition(-row, k - 1)[:k]
            else:
                top = np.arange(len(row))
            top_sims = row[top]
            mask = top_sims >= ORPHAN_KNN_MIN_SIM
            if not np.any(mask):
                continue
            chosen = top[mask]
            weights = np.square(top_sims[mask], dtype=np.float64)
            vec = (weights[:, None] * core_matrix[anchor_core_arr[chosen]]).sum(axis=0)
            norm = float(np.linalg.norm(vec))
            if norm > NORM_EPS and np.isfinite(norm):
                placed.append((orphan_keys[start + offset], (vec / norm).astype(np.float32).tobytes()))
    if not placed:
        return rows
    rows.extend(placed)
    rows.sort(key=lambda item: item[0])
    return rows


def calculate(captured, now, *, keep_collaborative=False, memory_bytes=None, fit_cache=None,
              new_generation=lambda: uuid.uuid4().hex):
    """Fit detached inputs, chaining later fingerprints through earlier stage outputs."""
    method, dim = captured.method, captured.dim
    baskets, weights = captured.baskets, captured.weights
    vectors = {}
    recording = RecordingModelUpdate()
    artist = None

    previous, inputs = captured.previous, captured.content
    discoveries, axes = captured.discoveries, captured.axes
    content_inputs = content_model.input_fingerprint(inputs, genre_axes=axes)
    content_changed = (not previous["model"] or not previous.get('coherent', True) or previous["inputs"] != content_inputs
                       or previous["revision"] != genre_catalog.REVISION)
    generation = previous
    if content_changed:
        if memory_bytes is not None:
            model = content_model.build_content_model(inputs.content, inputs.audio, genre_axes=axes, policy=inputs.policy)
            estimated = (len(inputs.keys) * (2048 + (model['ncat'] + len(model['cont'])) * 32))
            if estimated > memory_bytes:
                raise MemoryBudgetExceeded(f'Content fit estimate {estimated} exceeds {memory_bytes} bytes')
        keys, matrix, model = content_model.build_library_content(inputs, genre_axes=axes)
        generation = {"generation": new_generation(), "model": json.dumps(model),
                      "revision": genre_catalog.REVISION, "inputs": content_inputs,
                      "library": [(key, matrix[i].tobytes()) for i, key in enumerate(keys)],
                      "discovered": content_model.encode_discovered(discoveries, model, genre_axes=axes)}
        vectors["rec_content_vectors"] = generation["library"]
        vectors["rec_discovered_content_vectors"] = generation["discovered"]
        recording = replace(recording, encoder=generation["model"], generation=generation["generation"],
                            genre_revision=generation["revision"], input_fingerprint=content_inputs)
    elif generation["model"]:
        # Discovery membership can change without changing the library's encoder.
        rows = content_model.encode_discovered(discoveries,
                                               json.loads(generation["model"]), genre_axes=axes)
        if dict(rows) != dict(generation["discovered"]):
            generation = {**generation, "generation": new_generation(), "discovered": rows}
            vectors["rec_discovered_content_vectors"] = rows
            recording = replace(recording, generation=generation["generation"])

    basket_keys = {key for basket in baskets for key in basket}
    orphan_candidates = sorted(
        key for key in (captured.eligible_keys - basket_keys)
        if _has_meaningful_content(inputs, key)
    )
    orphan_stamp = (orphan_candidates, content_inputs) if orphan_candidates and generation.get('library') else None
    fit_inputs = _fingerprint(['canonical-baskets-2', method, dim, baskets, weights, orphan_stamp])
    if keep_collaborative:
        recording = replace(recording, fit_fingerprint=fit_inputs)
    elif captured.recording_fit != fit_inputs:
        _check_fit_memory(baskets, dim, memory_bytes)
        def fit_tracks():
            keys, matrix = training.build_vectors_from_baskets(baskets, dim=dim, method=method, weights=weights)
            return _place_orphans(keys, matrix, orphan_candidates, generation.get('library') or ())
        vectors['rec_vectors'] = (fit_cache.vectors('tracks', fit_inputs, fit_tracks)
                                  if fit_cache is not None else fit_tracks())
        recording = replace(recording, fit_fingerprint=fit_inputs)

    profiles, artist_baskets = captured.artist_profiles, captured.artist_baskets
    artist_inputs = _fingerprint([content_character.VERSION, artist_baskets, profiles])
    if captured.artist_fit != artist_inputs:
        _check_fit_memory(artist_baskets, training.DIM, memory_bytes)
        def fit_artists():
            keys, matrix = artist_model.fit_artist_baskets(artist_baskets)
            return [(key, matrix[i].tobytes()) for i, key in enumerate(keys)]
        artist_collab_inputs = _fingerprint([training.DIM, artist_baskets])
        vectors['rec_artist_vectors'] = (fit_cache.vectors('artists', artist_collab_inputs, fit_artists)
                                         if fit_cache is not None else fit_artists())
        model = artist_model.build_artist_content_model(profiles)
        rows = []
        for artist in sorted(profiles):
            vector = artist_model.encode_artist_content(model, profiles[artist])
            if vector is not None:
                rows.append((artist, vector.tobytes()))
        vectors["rec_artist_content_vectors"] = rows
        artist = ArtistModelUpdate(encoder=json.dumps(model), fit_fingerprint=artist_inputs)

    check_stopping()
    return {"vectors": vectors, "artist": artist,
            "recording": None if recording == RecordingModelUpdate() else recording,
            "tracks": len(vectors.get("rec_vectors", ())) if "rec_vectors" in vectors
                      else captured.track_count}


