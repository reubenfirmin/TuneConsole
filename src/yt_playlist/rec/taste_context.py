"""Build independently weighted listening contexts from playlists, albums and choices."""
import math
import time

import numpy as np

from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE
from yt_playlist.core.listening_calendar import day_at
from yt_playlist.library import listening_evidence
from yt_playlist.library.listening_window import choice_timezone
from yt_playlist.rec import album_feedback_state, embedding_vectors as vectors, rec_params, vector_math


class PlaylistTaste:
    """Normalized context centroids and their relative serving weights."""

    def __init__(self, titles, centroids, weights, pids=()):
        self.titles = list(titles)
        self.centroids = centroids
        self.weights = weights
        self.pids = list(pids)

    def __bool__(self):
        return len(self.titles) > 0

    def context_contributions(self, vec):
        """Signed, weighted context fits for explanations and the discovery eligibility gate."""
        if not self.titles:
            return np.zeros(0)
        v = vec / (np.linalg.norm(vec) + 1e-9)
        return self.weights * (self.centroids @ v)

    def allocated_scores(self, vectors):
        """Rank within each interest, then allocate slots by its serving weight.

        Unlike a linear sum of cosines this cannot turn separated interests into a midpoint.
        Shared candidates appear once. Deterministic ties preserve the candidate input order.
        """
        size = len(vectors)
        if not self.titles or not size:
            return np.zeros(size)
        normalized = vectors / (np.linalg.norm(vectors, axis=1, keepdims=True) + 1e-9)
        similarities = self.centroids @ normalized.T
        if len(self.titles) == 1:
            # No allocation is needed for a single interest. Keep equal fits equal
            # and preserve cosine scale for the recent and same-day adjustments.
            return similarities[0]
        orders = np.argsort(-similarities, axis=1, kind="stable")
        positions = np.zeros(len(self.titles), dtype=int)
        taken = np.zeros(len(self.titles), dtype=int)
        seen, ranked = set(), []
        while len(ranked) < size:
            priorities = np.where(positions < size, self.weights / (taken + 1), -1)
            tied = np.flatnonzero(priorities == priorities.max())
            context = max(tied, key=lambda i: similarities[i, orders[i, min(positions[i], size - 1)]])
            if priorities[context] <= 0:
                break
            while positions[context] < size and int(orders[context, positions[context]]) in seen:
                positions[context] += 1
            if positions[context] == size:
                continue
            candidate = int(orders[context, positions[context]])
            positions[context] += 1
            taken[context] += 1
            seen.add(candidate)
            ranked.append(candidate)
        result = np.zeros(size)
        for rank, candidate in enumerate(ranked):
            result[candidate] = 1 - rank / size
        return result


def _playlist_track_rows(store, idx):
    """(title, pid, matrix-row indices) for each non-excluded playlist with at least one modeled
    track. Generated + grab-bag catch-all playlists are skipped (they don't shape taste)."""
    excluded = store.rec_eligibility.excluded_playlist_ids()  # generated playlists don't shape taste
    catchall = store.rec_eligibility.catchall_playlist_ids()  # overlarge grab-bags carry weak signal
    eligible = [p for p in store.playlists.get_playlists()
                if p.id not in excluded and p.id not in catchall]
    track_keys = store.playlists.get_playlists_track_keys([p.id for p in eligible])
    result = []
    for p in eligible:
        rows = [idx[k] for k in track_keys.get(p.id, ()) if k in idx]
        if rows:
            result.append((p.title, p.id, rows))
    return result


_centroid_from_rows = vector_math.centroid


def _centroids_from_playlist_rows(M, rows, stats) -> PlaylistTaste:
    """Pure: normalized, play-weighted centroid per playlist row-set. `stats` = {pid: (last_ts, count)}."""
    titles, cents, ws, pids = [], [], [], []
    for title, pid, item_rows in rows:
        c = _centroid_from_rows(M, item_rows)
        if c is None:
            continue
        titles.append(title)
        cents.append(c)
        ws.append(stats.get(pid, (None, 0))[1] or 0)        # how much you listen to this playlist
        pids.append(pid)
    if not titles:
        return PlaylistTaste([], np.zeros((0, 0)), np.zeros(0))
    w = np.asarray(ws, dtype=np.float64)
    w = w / w.sum() if w.sum() > 0 else np.full(len(titles), 1.0 / len(titles))   # uniform if no plays
    return PlaylistTaste(titles, np.asarray(cents), w, pids)


def _listening_days(store, now):
    """Share admitted recording days across both spaces, counting overlapping votes once."""
    def read():
        publication = store.rec_proposals.get_proposals(PERMANENT_SURFACE) or {}
        current = publication.get('current', {})
        if 'stages' not in current:
            return None  # Keep the serving fallback during the initial build.
        since = now - rec_params.get_param(store, 'recent_horizon_days') * 86400
        days = {}
        for row in listening_evidence.eligible_plays(store, since, now):
            if 'completed_at' not in row:
                days.setdefault(row['identity_key'], set()).add(row['day'])
        if current['through'] <= now:
            for axis, weight in publication.get('weights', {}).items():
                if weight <= 1.:
                    continue
                for event in publication['evidence'].get(axis, ()):
                    if event['source'] in ('Play', 'Track choice', 'Like'):
                        days.setdefault(event['key'], set()).add(event['day'])
        return {key: len(dates) for key, dates in days.items()}
    return store.memoized_read(('context-listening-days', now), read)


def _playlist_centroids(store, M, idx, days=None) -> PlaylistTaste:
    """Per-playlist taste model over a vector space: each non-excluded playlist's normalized centroid in
    `M` (rows indexed by `idx` = {key: row}), play-weighted. Shared by playlist_taste (co-occurrence
    space) and content_taste (#38, content space)."""
    rows = _playlist_track_rows(store, idx)
    if days is None:
        stats = store.charts.get_playlist_listen_stats()
    else:
        counts = {idx[key]: count for key, count in days.items() if key in idx}
        stats = {pid: (None, sum(counts.get(i, 0) for i in set(items))) for _, pid, items in rows}
    return _centroids_from_playlist_rows(M, rows, stats)


def _behavior_centroid(store, M, idx, days=None):
    """Unit centroid of the tracks you've actually played, in vector space M (the behavior taste signal,
    #38). Flat membership: the A/B found play-count/like/save weighting added nothing over plain played-
    membership, so this stays simple. None when nothing you've played is modeled."""
    keys = store.rec_query.play_counts() if days is None else days
    rows = [idx[k] for k in keys if k in idx]
    return _centroid_from_rows(M, rows)


def _confirmed_days(dates, through, horizon, rules=None):
    from yt_playlist.rec import permanent_taste
    confirmed = {}
    for browse, tracks in dates.items():
        for key, days in tracks.items():
            votes = {day: [day, 1.] for day in days if day <= through}
            kept = permanent_taste.graduate(votes, horizon, through=through, rules=rules or permanent_taste.DEFAULTS)
            if kept:
                confirmed.setdefault(browse, {})[key] = len(kept)
    return confirmed


def _with_albums(store, taste, matrix, index, days, now):
    """Keep release interests separate in either vector space, including cold saved libraries."""
    base = rec_params.get_param(store, "album_saved_weight")
    returns = rec_params.get_param(store, "album_return_weight")
    feedback = album_feedback_state.state(store)
    choices = store.rec_proposals.get_proposals('choice_interests') or {}
    confirmed = choices.get('album_track_days', {})
    if days is not None:
        from yt_playlist.rec import permanent_taste
        confirmed = _confirmed_days(choices.get('album_dates', {}), day_at(now, choice_timezone(store)),
                                    rec_params.get_param(store, 'recent_horizon_days'), permanent_taste.choice_rules(store))
    include_browse = set(confirmed) | {browse for browse, item in feedback.items() if item['kind'] == 'more'}
    albums = store.memoized_read(('taste-album-inputs', frozenset(include_browse), now),
        lambda: store.collection.taste_album_contexts(include_browse=include_browse, track_days=days))
    feedback_weight = rec_params.get_param(store, "album_feedback_weight") if any(
        item['kind'] == 'more' for item in feedback.values()) else 0.
    return album_contexts_from_inputs(taste, matrix, index, albums, feedback, confirmed,
        saved_weight=base, return_weight=returns, feedback_weight=feedback_weight)


def album_contexts_from_inputs(taste, matrix, index, albums, feedback, confirmed, *,
                               saved_weight, return_weight, feedback_weight):
    titles, cents = list(taste.titles), list(taste.centroids)
    weights = list(taste.weights * max(1, len(taste.titles)))
    pids = list(taste.pids)
    contexts = list(getattr(taste, "sources", [{"kind": "playlist", "id": p} for p in pids]))
    base, returns = saved_weight, return_weight
    for album in albums:
        judgment = feedback.get(album["browse"], {}).get("kind")
        if judgment == "reject":
            continue
        rows = [index[k] for k in album["keys"] if k in index]
        if not rows:
            continue
        whole = matrix[rows].mean(0)
        whole_norm = np.linalg.norm(whole)
        saved_weight = base * bool(album["saved"]) if whole_norm else 0.
        # Average per-track log return days over the full release, including unheard
        # and unmodeled tracks in the denominator. Never pool different songs' days
        # into invented returns. Whole-record repeats retain length-neutral support.
        # Organic history and deliberate queue observations can overlap. Taking
        # the stronger per-track day count avoids counting either source twice;
        # mixed-source days without a shared calendar remain conservative.
        track_days = {key: max(count, confirmed.get(album['browse'], {}).get(key, 0))
                      for key, count in album['track_days'].items()}
        repeated = [(index[key], math.log(count)) for key, count in track_days.items()
                    if count >= 2 and key in index] if album["tracklist_complete"] else []
        return_weight = 0.
        center = saved_weight * whole / whole_norm if whole_norm else np.zeros(matrix.shape[1])
        if repeated:
            repeated_rows, strengths = zip(*repeated)
            heard = np.average(matrix[list(repeated_rows)], axis=0, weights=strengths)
            heard_norm = np.linalg.norm(heard)
            if heard_norm:
                return_weight = returns * sum(strengths) / len(album["keys"])
                center = center + return_weight * heard / heard_norm
        weight = saved_weight + return_weight
        if judgment == "more":
            # This is an explicit release judgment, so its geometry can include
            # the full record even when organic returns cover only a few favorites.
            center = whole
            weight = max(1., weight) * feedback_weight
        norm = np.linalg.norm(center)
        if weight <= 0 or norm == 0:
            continue
        titles.append(f"{album['artist']} · {album['title']}")
        cents.append(center / norm)
        weights.append(weight)
        pids.append(None)
        contexts.append({"kind": "album", "id": album["id"], "browse": album["browse"],
                         "saved": bool(album["saved"]), "return_days": max(track_days.values(), default=0),
                         "return_coverage": (sum(count >= 2 for count in track_days.values()) / len(album['keys'])
                                             if album['tracklist_complete'] else None),
                         "return_weight": return_weight,
                         "tracklist_complete": album["tracklist_complete"],
                         "feedback": judgment,
                         "modeled_tracks": len(rows), "known_tracks": len(album["keys"])})
    if not titles:
        return taste
    weights = np.asarray(weights, dtype=np.float64)
    result = PlaylistTaste(titles, np.asarray(cents), weights / weights.sum(), pids)
    result.sources = contexts
    return result


def _with_choices(store, taste, matrix, index, *, content=False, now=None):
    from yt_playlist.rec import choice_learning
    interests = choice_learning.contexts(store, now)
    if not interests:
        return taste
    sources = getattr(taste, 'sources', ())
    saved_albums = {source.get('browse') for source in sources if source['kind'] == 'album'}
    album_ids = [interest['option_id'] for interest in interests if interest['format'] == 'albums']
    preferred = store.collection.preferred_album_ids(set(album_ids) | saved_albums)
    feedback = album_feedback_state.state(store, album_ids)
    basis = vectors.content_space_id(store) if content and any(
        interest.get('feature') and not any(key in index for key in interest['keys'])
        for interest in interests if interest['format'] != 'mixes') else None
    return choice_contexts_from_inputs(taste, matrix, index, interests, preferred, feedback,
        content=content, basis=basis)


def choice_contexts_from_inputs(taste, matrix, index, interests, preferred, feedback, *, content, basis):
    titles, cents = list(taste.titles), list(taste.centroids)
    weights = list(taste.weights * max(1, len(taste.titles)))
    pids = list(taste.pids)
    sources = list(getattr(taste, "sources", [{"kind": "playlist" if p is not None else "history"} for p in pids]))
    saved_albums = {source.get("browse") for source in sources if source["kind"] == "album"}
    saved_albums = {preferred[browse] for browse in saved_albums}
    for interest in interests:
        if interest['format'] not in ('albums', 'search'):
            continue  # A displayed theme/genre choice cannot define a track-vector centroid.
        # Saved releases already supply a deliberate collecting context. Do not count that
        # same album again merely because the listener launched it from our surface.
        if interest["format"] == "albums" and (preferred[interest["option_id"]] in saved_albums
                or feedback.get(interest["option_id"], {}).get("kind") == "reject"):
            continue
        rows = [index[key] for key in interest["keys"] if key in index]
        center = matrix[rows].mean(0) if rows else None
        if center is None and content and interest.get("feature"):
            if interest.get("basis") == basis:
                center = np.asarray(interest["feature"])
        if center is None or len(center) != matrix.shape[1] or np.linalg.norm(center) == 0:
            continue
        titles.append({"albums": "Album choice", "search": "Song choice"}[interest["format"]])
        cents.append(center / np.linalg.norm(center))
        weights.append(interest["weight"])
        pids.append(None)
        sources.append({"kind": interest["format"], "id": interest["option_id"],
                        "days": interest["days"], "episodes": interest["episodes"],
                        "layer_weights": interest["layer_weights"], "at": interest["at"]})
    if not titles:
        return taste
    weights = np.asarray(weights, dtype=np.float64)
    result = PlaylistTaste(titles, np.asarray(cents), weights / weights.sum(), pids)
    result.sources = sources
    return result


def playlist_taste(store, *, now=None, vector_space=None) -> PlaylistTaste:
    """Separate playlist, album and choice contexts in the co-occurrence embedding.

    The #56 experiment rejected blending a flat lifetime listening centroid into
    existing contexts. Listening supplies a fallback only when those contexts are empty.
    """
    if vector_space is None:
        keys, V, idx = store.memoized_read(('collaborative-vectors',), lambda: vectors.load_vectors(store))
    else:
        keys, V, idx = vector_space
    if V is None:
        return PlaylistTaste([], np.zeros((0, 0)), np.zeros(0))
    now = time.time() if now is None else now
    days = _listening_days(store, now)
    base = store.memoized_read(('playlist-centroids', now), lambda: _playlist_centroids(store, V, idx, days))
    pt = _with_choices(store, _with_albums(store, base, V, idx, days, now), V, idx, now=now)
    if pt:
        return pt
    bc = _behavior_centroid(store, V, idx, days)
    if bc is None:
        return pt
    return PlaylistTaste(["Your listening"], bc[None, :], np.array([1.0]), [None])


def content_taste(store, *, snapshot=None, now=None) -> PlaylistTaste:
    """The content-space (genre/era + audio) sibling of playlist_taste (#38). Builds per-playlist taste
    centroids over the CONTENT vectors, so genre/era-described tracks that have no co-occurrence vector
    can still be ranked by how well they fit the contexts you actually play, no projection needed.
    Empty until content vectors are built. Pass the candidate generation's snapshot when scoring
    vectors that were loaded separately, so a concurrent rebuild cannot change column meanings."""
    ckeys, CV, cidx = vectors.load_content_vectors(store, snapshot=snapshot)
    if CV is None:
        return PlaylistTaste([], np.zeros((0, 0)), np.zeros(0))
    now = time.time() if now is None else now
    days = _listening_days(store, now)
    base = _playlist_centroids(store, CV, cidx, days)
    return _with_choices(store, _with_albums(store, base, CV, cidx, days, now), CV, cidx, content=True, now=now)
