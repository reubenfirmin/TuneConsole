"""Compose the NOW reading used by recommendation ranking and allocation."""
from collections.abc import Mapping
from dataclasses import dataclass
import json
import math
import time

import numpy as np

from yt_playlist.util import genre_map
from yt_playlist.composition import listening_composition as layers
from yt_playlist.rec import album_feedback_state, embedding_vectors as vectors, mix_tuning, rec_params, transient, vector_math
from yt_playlist.rec import group_viz
from yt_playlist.rec.taste_analysis import taste_breadth
from yt_playlist.rec.taste_context import PlaylistTaste
from yt_playlist.repos import live_group_queries


# Added to an L2 norm before dividing so a zero/degenerate vector normalises to ~0 rather than raising
# or producing NaNs. Tiny relative to any real unit vector, so it never perturbs a result.
_NORM_EPS = 1e-9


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


def _playlist_centroids(store, M, idx) -> PlaylistTaste:
    """Per-playlist taste model over a vector space: each non-excluded playlist's normalized centroid in
    `M` (rows indexed by `idx` = {key: row}), play-weighted. Shared by playlist_taste (co-occurrence
    space) and content_taste (#38, content space)."""
    stats = store.charts.get_playlist_listen_stats()                # {pid: (last_ts, listen_count)}
    rows = _playlist_track_rows(store, idx)
    return _centroids_from_playlist_rows(M, rows, stats)


def _behavior_centroid(store, M, idx):
    """Unit centroid of the tracks you've actually played, in vector space M (the behavior taste signal,
    #38). Flat membership: the A/B found play-count/like/save weighting added nothing over plain played-
    membership, so this stays simple. None when nothing you've played is modeled."""
    rows = [idx[k] for k in store.rec_query.play_counts() if k in idx]
    return _centroid_from_rows(M, rows)


def _with_albums(store, taste, matrix, index):
    """Keep release interests separate in either vector space, including cold saved libraries."""
    base = rec_params.get_param(store, "album_saved_weight")
    returns = rec_params.get_param(store, "album_return_weight")
    feedback = album_feedback_state.state(store)
    confirmed = (store.rec_proposals.get_proposals('choice_interests') or {}).get('album_track_days', {})
    include_browse = set(confirmed) | {browse for browse, item in feedback.items() if item['kind'] == 'more'}
    albums = store.memoized_read(('taste-album-inputs', frozenset(include_browse)),
        lambda: store.collection.taste_album_contexts(include_browse=include_browse))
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
        if interest['format'] == 'mixes':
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
        titles.append({"albums": "Album choice", "mixes": "Mix choice", "radio": "On air choice"}[interest["format"]])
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
    base = store.memoized_read(('playlist-centroids',), lambda: _playlist_centroids(store, V, idx))
    pt = _with_choices(store, _with_albums(store, base, V, idx), V, idx, now=now)
    if pt:
        return pt
    bc = _behavior_centroid(store, V, idx)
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
    return _with_choices(store, _with_albums(store, _playlist_centroids(store, CV, cidx), CV, cidx), CV, cidx, content=True, now=now)


# The largest preference multiplier the axes can produce: four axes, each clamped to GENRE_MAX. At
# this cap the bound below is a mathematical no-op, which is why it is the default.
AXIS_WEIGHT_UNBOUNDED = rec_params.GENRE_MAX ** 4


def axis_adjusted_scores(scores, mult, cap=AXIS_WEIGHT_UNBOUNDED):
    """Re-weight taste scores by a precomputed per-key multiplier (generalizes genre weighting).

    #86: rank/percentile base (bounds pool influence; see vector_math.percentile_scores), not
    shift-by-min. No-op when `mult` is falsy or all-neutral. Returns a new {key: score}.

    `cap` bounds the multiplier from ABOVE only. The base is a percentile in (0, 1] while the
    multiplier reaches 16, so uncapped it doesn't tilt the ranking, it replaces it: a favored track
    at the 50th percentile of taste fit beats an unfavored one at the 99th. And since only a track
    with a known genre/era can earn a multiplier, a part-tagged library hides its untagged half
    entirely - measured on a 30%-tagged library, the Catalog surface's top 60 was 100% tagged.
    Capping at ~1.4 turns preference back into a strong tilt. Nothing is bounded from BELOW: a muted
    genre (weight 0) must stay a hard exclusion, and a de-emphasis must keep biting."""
    if not scores or not mult or all(m == 1.0 for m in mult.values()):
        return scores
    base = vector_math.percentile_scores(scores)
    return {k: base[k] * min(cap, mult.get(k, 1.0)) for k in scores}


# Breadth steering (#7): how far one full drag of the bias can push a single family's weight. The
# raw factor is share**(-bias*gain); these clamp it so a vanishingly rare family can't explode (nor a
# dominant one collapse) before it folds in with the manual genre weights.
BREADTH_FACTOR_MIN = 0.25


BREADTH_FACTOR_MAX = 4.0


def _breadth_factors(shares, bias, gain):
    """Per-genre-family multiplier that tilts how broad vs focused the feed's genre mix is (#7).

    This is the math kernel behind the interactive Breadth bar. It redistributes weight *across the
    families you already listen to* (it never invents genres you don't have):

      factor(fam) = clamp( r(fam) ** (-bias * gain) ),  where r(fam) = share(fam) * n_families

    `r` is a family's prominence relative to an even split (r=1 means exactly average). The exponent
    is what makes the dial work:
      - bias = 0  -> exponent 0 -> every factor is 1.0 (returned as {} so callers no-op): no change.
      - bias > 0  (eclectic) -> negative exponent -> rare families (r<1) lift above 1, dominant
        families (r>1) drop below 1. The genre distribution flattens toward uniform (higher entropy =
        more breadth), so your under-played families surface more.
      - bias < 0  (focused) -> the mirror image: dominant families are boosted, rare ones damped, so
        the feed concentrates on your core.

    Args:
        shares: {family: play_share} from `taste_breadth` (shares sum to ~1 over present families).
        bias:   the steer in [-1, +1] (0 neutral, + eclectic, - focused).
        gain:   sensitivity; one full drag roughly doubles a half/double-average family at gain=1.

    Returns {family: multiplier}, or {} when there's nothing to redistribute (neutral bias, or one
    family or fewer -> no spread to tilt). Callers treat a missing family as a neutral 1.0.
    """
    n = len(shares)
    if bias == 0.0 or n <= 1:
        return {}
    factors = {}
    for fam, share in shares.items():
        r = share * n                                  # prominence vs an even split (1.0 = average)
        raw = r ** (-bias * gain) if r > 0 else BREADTH_FACTOR_MAX   # r==0 -> maximally rare -> ceiling
        factors[fam] = max(BREADTH_FACTOR_MIN, min(BREADTH_FACTOR_MAX, raw))
    return factors


def _axis_mult(weights, kind, token, standing, leans, fparams):
    """One axis's multiplier: permanent weight x standing lean x transient facet multiplier, or a
    neutral 1.0 when the track has no value on that axis (token is None). Unifies the identical chain
    used for genre family, sub-genre, era and artist. fparams = (facet_gain, facet_mult_min, facet_mult_max)."""
    if token is None:
        return 1.0
    full = f"{kind}:{token}"
    transient_mult = transient.facet_multiplier(leans.get(full, 0.0), *fparams)
    return weights.get(token, 1.0) * standing.get(full, 1.0) * transient_mult


@dataclass(frozen=True)
class FacetPreferences:
    weights: dict
    standing: dict
    recent: dict
    parameters: tuple


def facet_preferences(store, now, *, recent=None):
    """Read the baseline with live steering, alongside the decaying facet adjustment."""
    weights = store.rec_model.get_weights(now=now,
        revert_halflife_d=rec_params.get_param(store, 'weight_revert_halflife_d'))
    if recent is None:
        recent = transient.facet_leans(store, now) if now is not None else {}
    standing = {} if now is not None and mix_tuning.expiry(store, now)['ordinary'] else store.rec_model.get_leans()
    params = tuple(rec_params.get_param(store, name) for name in ('facet_gain', 'facet_mult_min', 'facet_mult_max'))
    return FacetPreferences(weights, standing, recent, params)


def facet_breakdown(store, now, *, weights=None, session=None):
    """Expose the individual contributions behind the current facet preferences."""
    standing = {} if now is not None and mix_tuning.expiry(store, now)['ordinary'] else store.rec_model.get_leans()
    return dict(
        weights=(store.rec_model.baseline_weights(now=now,
                     revert_halflife_d=rec_params.get_param(store, 'weight_revert_halflife_d'))
                 if weights is None else weights),
        session=store.rec_model.get_session_weights(now) if session is None else session,
        standing=standing,
        leans=transient.facet_leans(store, now),
        fparams=tuple(rec_params.get_param(store, name) for name in
                      ('facet_gain', 'facet_mult_min', 'facet_mult_max')))


def _family_preferences(facets, groups):
    genres = {axis[6:]: value for axis, value in facets.weights.items() if axis.startswith('genre:')}
    result = {}
    for identity, group in groups:
        families = group.get('families', ())
        mass = sum(count for _, count in families)
        result[identity] = (sum(count * _axis_mult(genres, 'genre', name, facets.standing,
                                                 facets.recent, facets.parameters)
                                for name, count in families) / mass) if mass else 1.
    return result


def mode_prior(store, now):
    """Use active-session mode balance, with TODAY as the prior before it has support."""
    evidence = layers.recent_evidence(store, now)
    commands = layers.listening(store)
    shares, _, _ = commands.now_mode_mix(now, evidence=evidence)
    gain = rec_params.get_param(store, 'now_gain')
    if shares and gain:
        return shares, gain
    shares, _, _ = commands.session_mode_mix(now, evidence=evidence)
    return shares, rec_params.get_param(store, 'session_alpha')


def mode_preferences(store, modes, now, facets, *, prior=None):
    """Supply one effective multiplier per mode to fallback allocation."""
    weights = _family_preferences(facets, ((mode['mode_id'], mode) for mode in modes))
    posterior, gain = mode_prior(store, now) if prior is None else prior
    return {identity: weight * (1. + gain * posterior.get(identity, 0.)) if posterior else weight
            for identity, weight in weights.items()}


def album_group_scores(store, now, scores, albums, release_vectors, content_matrix, content_index, genre_axes):
    """Use current membership or a supported match to group representatives."""
    head = group_viz.prepared(store)
    posterior, gain = group_prior(store, head, now) if head else ({}, 0.)
    if not posterior or not gain:
        return scores
    current_groups = {group['group_id'] for group in head['groups']}
    keys = (key for album in albums for key in album.get('keys') or ())
    members = live_group_queries.member_keys(store.conn, keys)
    masses, unassigned = np.zeros(len(albums)), []
    for i, album in enumerate(albums):
        keys = set(album.get('keys') or ())
        identities = [members[key] for key in keys if members.get(key) in current_groups]
        if identities:
            masses[i] = sum(posterior.get(group, 0.) for group in identities) / len(keys)
        elif (any(genre_axes.get(album.get('genre'), (None, None)))
              or any(key in content_index for key in keys)) and content_matrix is not None:
            unassigned.append(i)
    if unassigned:
        # A bounded set of actual member recordings represents each current group in
        # the same content generation used to encode the release.
        groups, centroids = [], []
        for group in head['groups']:
            rows = [content_index[key] for key in group.get('rep_keys', ()) if key in content_index]
            if rows:
                center = content_matrix[rows].mean(0)
                norm = np.linalg.norm(center)
                if norm:
                    groups.append(group)
                    centroids.append(center / norm)
        if centroids:
            member_axes = store.genres.feature_axes(label for group in groups for label, _ in group.get('genres', ()))
            signatures = [(set(member_axes[label][1] for label, _ in group.get('genres', ()) if member_axes[label][1]),
                           {label for label, _ in group.get('families', ())}) for group in groups]
            similarities = release_vectors[unassigned] @ np.stack(centroids).T
            for i, matches in zip(unassigned, similarities, strict=True):
                album = albums[i]
                if not any(key in content_index for key in album.get('keys') or ()):
                    family, genre = genre_axes.get(album.get('genre'), (None, None))
                    # A matching release year is insufficient style evidence.
                    matches = np.where([genre in group_genres or family in group_families
                                        for group_genres, group_families in signatures], matches, 0.)
                best = int(matches.argmax())
                fit = matches[best]
                if fit > 0 and np.count_nonzero(np.isclose(matches, fit)) == 1:
                    masses[i] = posterior.get(groups[best]['group_id'], 0.) * min(1., float(fit))
    return scores * (1. + gain * masses)


def group_prior(store, head, now):
    """Use current group membership for NOW, falling back to the decayed TODAY share."""
    (current, _, _), (today, _, _) = group_viz.group_readings(store, now, head)
    _, shares, gain = group_viz.group_prior_source(store, current, today)
    return shares, gain


def group_preferences(store, head, now, *, prior=None, recent=None):
    """Combine exact group and broader genre preferences with the active listening share."""
    if recent is None:
        recent = transient.prepared_facet_leans(store, now, include_groups=True)
    facets = facet_preferences(store, now, recent=recent)
    weights = _family_preferences(facets, ((group['group_id'], group) for group in head['groups']))
    group_weights = {axis[6:]: weight for axis, weight in facets.weights.items() if axis.startswith('group:')}
    shares, gain = prior if prior is not None else group_prior(store, head, now)
    return {identity: weight * _axis_mult(group_weights, 'group', identity, facets.standing,
                                         facets.recent, facets.parameters) * (1. + gain * shares.get(identity, 0.))
            for identity, weight in weights.items()}


def _pop_band(popularity, threshold):
    """The popularity-axis token for a track (#43), or None (neutral) when it has no popularity or sits
    below the mainstream cut. One band today ('mainstream', what the 'too mainstream' dismiss steers);
    unknown popularity stays neutral, so the axis never excludes what we cannot classify."""
    if popularity is None:
        return None
    return "mainstream" if popularity >= threshold else None


def center_known_weights(weights, present):
    """Keep unavailable metadata neutral when known candidates share an upside multiplier.

    Center only positive, available weights; explicit zeros remain exclusions. The warm and cold
    rankers use this same contract so enrichment coverage cannot itself become preference evidence.
    """
    if all(present.get(k, False) for k in weights):
        return dict(weights)
    known = [v for k, v in weights.items() if present.get(k, False) and v > 0]
    center = math.exp(sum(math.log(v) for v in known) / len(known)) if known else 1.0
    return {k: (1.0 if not present.get(k, False) else v / center if v > 0 else v)
            for k, v in weights.items()}


def _axis_inputs(store, keys, now=None, *, metadata=None, recent=None):
    """Acquisition: every store-derived input `_compute_axis_weights` needs to score `keys`.
    None when every factor is neutral (permanent weights, leans and breadth all no-op), so the
    caller can skip scoring entirely."""
    now = time.time() if now is None else now
    facets = facet_preferences(store, now, recent=recent)
    w = facets.weights
    gw = {a[len("genre:"):]: v for a, v in w.items() if a.startswith("genre:")}
    ew = {a[len("era:"):]: v for a, v in w.items() if a.startswith("era:")}
    aw = {a[len("artist:"):]: v for a, v in w.items() if a.startswith("artist:")}
    pw = {a[len("pop:"):]: v for a, v in w.items() if a.startswith("pop:")}
    leans, standing = facets.recent, facets.standing
    # Breadth steer (#7): a per-family tilt derived from your current genre spread. Only computed when
    # the bias is off-center (the taste_breadth query isn't worth running at the neutral default), and
    # it must keep the overlay alive below even when every genre/era/artist weight is neutral.
    bias = 0 if mix_tuning.expiry(store, now)['ordinary'] else rec_params.get_param(store, "breadth_bias")
    bfac = _breadth_factors(taste_breadth(store)["families"], bias,
                            rec_params.get_param(store, "breadth_gain")) if bias else {}
    perm_neutral = all(v == 1.0 for v in
                       list(gw.values()) + list(ew.values()) + list(aw.values()) + list(pw.values()))
    if perm_neutral and not leans and not standing and not bfac:
        return None
    keys = list(keys)
    if metadata is None:
        dao = store.rec_query
        genres, decades, artists, pops = store.memoized_read(('track-preference-facts', tuple(keys)),
            lambda: (dao.track_genres(keys), dao.track_decades(keys), dao.track_artists(keys), dao.track_popularity(keys)))
    else:
        genres, decades, artists, pops = ({k: row[name] for k, row in metadata.items() if row.get(name) is not None}
                                         for name in ('genre', 'decade', 'artist', 'popularity'))
    pop_min = rec_params.get_param(store, "pop_mainstream_min")
    genre_axes = store.genres.feature_axes(genres.values())
    return dict(keys=keys, gw=gw, ew=ew, aw=aw, pw=pw, leans=leans, standing=standing, bfac=bfac,
               genres=genres, decades=decades, artists=artists, pops=pops, pop_min=pop_min,
               fparams=facets.parameters, genre_axes=genre_axes)


def _axis_center(values, present):
    """Geometric-mean center for positive known weights; 1.0 when every candidate is known."""
    if all(present):
        return 1.0
    known = [v for v, p in zip(values, present) if p and v > 0]
    return math.exp(sum(math.log(v) for v in known) / len(known)) if known else 1.0


def _axis_state(inputs):
    """Keep the small preference maps needed to reconstruct exact axis details for a subset."""
    return {
        "gw": inputs["gw"], "ew": inputs["ew"], "aw": inputs["aw"], "pw": inputs["pw"],
        "leans": inputs["leans"], "standing": inputs["standing"], "bfac": inputs["bfac"],
        "pop_min": inputs["pop_min"], "fparams": inputs["fparams"],
    }


def _compute_axis_weights(inputs, with_details=False, *, with_centers=False):
    """Pure: {key: genre_w * era_w * artist_w * pop_w} from already-acquired weights/leans/metadata
    (`inputs`, from `_axis_inputs`), where each axis weight is permanent x standing lean x the
    transient facet multiplier (live 'more/less this facet')."""
    keys, genre_axes = inputs["keys"], inputs["genre_axes"]
    gw, ew, aw, pw = inputs["gw"], inputs["ew"], inputs["aw"], inputs["pw"]
    leans, standing, bfac = inputs["leans"], inputs["standing"], inputs["bfac"]
    genres, decades, artists, pops = inputs["genres"], inputs["decades"], inputs["artists"], inputs["pops"]
    pop_min, fparams = inputs["pop_min"], inputs["fparams"]
    lo, hi = rec_params.GENRE_MIN, rec_params.GENRE_MAX

    if not with_details:
        n = len(keys)
        gm_vals, em_vals, am_vals, pm_vals = [0.0] * n, [0.0] * n, [0.0] * n, [0.0] * n
        g_pres, e_pres, a_pres = [False] * n, [False] * n, [False] * n
        for i, k in enumerate(keys):
            fam, sub = genre_axes.get(genres.get(k), ('', None) if k in genres else (None, None))
            breadth = bfac.get(fam, 1.0)
            gm = _axis_mult(gw, "genre", fam, standing, leans, fparams) * breadth
            if sub and sub != fam:
                gm *= _axis_mult(gw, "genre", sub, standing, leans, fparams)
            dec = decades.get(k)
            art = artists.get(k)
            em = _axis_mult(ew, "era", dec, standing, leans, fparams)
            am = _axis_mult(aw, "artist", art, standing, leans, fparams)
            pm = _axis_mult(pw, "pop", _pop_band(pops.get(k), pop_min), standing, leans, fparams)
            gm_vals[i] = max(lo, min(hi, gm))
            em_vals[i] = max(lo, min(hi, em))
            am_vals[i] = max(lo, min(hi, am))
            pm_vals[i] = max(lo, min(hi, pm))
            g_pres[i] = fam is not None
            e_pres[i] = dec is not None
            a_pres[i] = bool(art)
        gc = _axis_center(gm_vals, g_pres)
        ec = _axis_center(em_vals, e_pres)
        ac = _axis_center(am_vals, a_pres)
        g_all = all(g_pres)
        e_all = all(e_pres)
        a_all = all(a_pres)
        mult = {}
        for i, k in enumerate(keys):
            gv = gm_vals[i] if g_all else (1.0 if not g_pres[i] else gm_vals[i] / gc if gm_vals[i] > 0 else gm_vals[i])
            ev = em_vals[i] if e_all else (1.0 if not e_pres[i] else em_vals[i] / ec if em_vals[i] > 0 else em_vals[i])
            av = am_vals[i] if a_all else (1.0 if not a_pres[i] else am_vals[i] / ac if am_vals[i] > 0 else am_vals[i])
            mult[k] = gv * ev * av * pm_vals[i]
        if with_centers:
            return mult, {"genre": (None if g_all else gc), "era": (None if e_all else ec), "artist": (None if a_all else ac)}
        return mult

    mult, details, present = {}, {}, {}
    for k in keys:
        fam, sub = genre_axes.get(genres.get(k), ('', None) if k in genres else (None, None))
        breadth = bfac.get(fam, 1.0)
        gm = _axis_mult(gw, "genre", fam, standing, leans, fparams) * breadth
        if sub and sub != fam:
            gm *= _axis_mult(gw, "genre", sub, standing, leans, fparams)
        em = _axis_mult(ew, "era", decades.get(k), standing, leans, fparams)
        am = _axis_mult(aw, "artist", artists.get(k), standing, leans, fparams)
        pm = _axis_mult(pw, "pop", _pop_band(pops.get(k), pop_min), standing, leans, fparams)
        axes = {"genre": max(lo, min(hi, gm)), "era": max(lo, min(hi, em)),
                "artist": max(lo, min(hi, am)), "popularity": max(lo, min(hi, pm))}
        present[k] = {"genre": fam is not None, "era": decades.get(k) is not None,
                      "artist": bool(artists.get(k)), "popularity": True}
        details[k] = {"axes": axes, "genre": fam, "subgenre": sub,
                      "era": decades.get(k), "artist": artists.get(k),
                      "popularity_band": _pop_band(pops.get(k), pop_min),
                      "breadth": breadth}

    # #114 metadata neutrality. A literal 1.0 for an unknown genre/year is not neutral when every
    # tagged candidate can collect an upside multiplier. Whenever an axis has missing candidates,
    # center the KNOWN positive multipliers on geometric mean 1.0 and leave unknowns at exactly 1.0.
    # Known zeros are explicit facet mutes and remain hard exclusions.
    for axis in ("genre", "era", "artist"):
        centered = center_known_weights({k: details[k]["axes"][axis] for k in keys},
                                        {k: present[k][axis] for k in keys})
        for k in keys:
            details[k]["axes"][axis] = centered[k]

    for k in keys:
        axes = details[k]["axes"]
        mult[k] = axes["genre"] * axes["era"] * axes["artist"] * axes["popularity"]
        details[k]["raw_product"] = mult[k]
        details[k]["metadata_present"] = present[k]
    return mult, details


def axis_details_for_subset(store, subset_keys, axis_state, axis_centers):
    """Build exact axis trace details for `subset_keys` using precomputed full-population centers."""
    keys = list(dict.fromkeys(subset_keys))
    if not keys or axis_state is None or axis_centers is None:
        return {}
    dao = store.rec_query
    genres = dao.track_genres(keys)
    decades = dao.track_decades(keys)
    artists = dao.track_artists(keys)
    pops = dao.track_popularity(keys)
    genre_axes = store.genres.feature_axes(genres.values())
    gw, ew, aw, pw = axis_state["gw"], axis_state["ew"], axis_state["aw"], axis_state["pw"]
    leans, standing, bfac = axis_state["leans"], axis_state["standing"], axis_state["bfac"]
    pop_min, fparams = axis_state["pop_min"], axis_state["fparams"]
    lo, hi = rec_params.GENRE_MIN, rec_params.GENRE_MAX
    gc, ec, ac = axis_centers["genre"], axis_centers["era"], axis_centers["artist"]
    details = {}
    for k in keys:
        fam, sub = genre_axes.get(genres.get(k), ('', None) if k in genres else (None, None))
        breadth = bfac.get(fam, 1.0)
        gm = _axis_mult(gw, "genre", fam, standing, leans, fparams) * breadth
        if sub and sub != fam:
            gm *= _axis_mult(gw, "genre", sub, standing, leans, fparams)
        dec = decades.get(k)
        art = artists.get(k)
        pop_band = _pop_band(pops.get(k), pop_min)
        em = _axis_mult(ew, "era", dec, standing, leans, fparams)
        am = _axis_mult(aw, "artist", art, standing, leans, fparams)
        pm = _axis_mult(pw, "pop", pop_band, standing, leans, fparams)
        gv, ev, av, pv = max(lo, min(hi, gm)), max(lo, min(hi, em)), max(lo, min(hi, am)), max(lo, min(hi, pm))
        pres = {"genre": fam is not None, "era": dec is not None, "artist": bool(art), "popularity": True}
        if gc is not None:
            gv = 1.0 if not pres["genre"] else (gv / gc if gv > 0 else gv)
        if ec is not None:
            ev = 1.0 if not pres["era"] else (ev / ec if ev > 0 else ev)
        if ac is not None:
            av = 1.0 if not pres["artist"] else (av / ac if av > 0 else av)
        axes = {"genre": gv, "era": ev, "artist": av, "popularity": pv}
        raw_product = gv * ev * av * pv
        details[k] = {
            "axes": axes, "genre": fam, "subgenre": sub,
            "era": dec, "artist": art, "popularity_band": pop_band,
            "breadth": breadth, "raw_product": raw_product, "metadata_present": pres,
        }
    return details


def _axis_weights_for(store, keys, now=None, with_details=False, *, metadata=None, recent=None):
    """{key: genre_w * era_w * artist_w * pop_w}, where each axis weight is permanent x standing lean x
    the transient facet multiplier (live 'more/less this facet'). None if every factor is neutral."""
    inputs = _axis_inputs(store, keys, now=now, metadata=metadata, recent=recent)
    if inputs is None:
        return None
    return _compute_axis_weights(inputs, with_details=with_details)


def _apply_axis_weights(store, sims, now=None, *, recent=None):
    """Re-weight a {key: taste-score} map by permanent preferences × the live transient facet leans,
    bounded by the axis_weight_cap knob (a strong 1.4x tilt by default; explicit mutes remain zero)."""
    mult = _axis_weights_for(store, list(sims), now=now, recent=recent)
    if mult is None:
        return sims
    return axis_adjusted_scores(sims, mult, cap=rec_params.get_param(store, "axis_weight_cap"))


def metadata_axis_weights(store, metadata, now):
    """Shared standing, recent and permanent steering over release/candidate metadata.

    Candidates need not be stored tracks. Missing axes use the same centered-neutral policy as
    the track scorer; this does not infer missing genre/year/popularity from unrelated tracks.
    """
    return _axis_weights_for(store, metadata, now=now, metadata=metadata)


def discovery_facet_weight(store, family, now, *, leans=None):
    """Apply effective genre weights and the direct RECENT lean to new artists.

    Returns a positive multiplier to scale a candidate's surfacing score by, or None to HARD-EXCLUDE
    it (when the family's permanent `genre:` weight is exactly 0: muting techno on the Taste tab
    yields zero techno discovery, matching the library's genre exclusions). The multiplier is
    permanent_weight × standing_lean × a DAMPED transient multiplier, so 'mute' bends hard while
    'less house lately' only nudges. An untagged candidate (family falsy) is neutral (1.0) and never
    excluded. We don't banish what we can't classify. The transient shape uses fixed registry
    defaults, independent of overrides for in-library ranking."""
    if not family:
        return 1.0
    perm = store.rec_model.get_weights(now=now, revert_halflife_d=rec_params.get_param(store, "weight_revert_halflife_d")).get(f"genre:{family}", 1.0)
    if perm == 0:
        return None
    standing = 1. if mix_tuning.expiry(store, now)['ordinary'] else store.rec_model.get_lean(f"genre:{family}")
    lean = (transient.facet_leans(store, now) if leans is None else leans).get(f"genre:{family}", 0.0)
    return discovery_multiplier(perm, standing, lean)


def discovery_album_facet_weights(store, families, now, *, recent=None):
    """Read NOW's composed discovery preferences once for the album pool."""
    facets = facet_preferences(store, now, recent=recent)
    weights = {}
    for family in families:
        if not family:
            weights[family] = 1.0
            continue
        axis = f'genre:{family}'
        weights[family] = discovery_multiplier(facets.weights.get(axis, 1.),
            facets.standing.get(axis, 1.), facets.recent.get(axis, 0.))
    return weights


def discovery_multiplier(permanent, standing, lean):
    if permanent == 0:
        return None
    tmult = transient.facet_multiplier(lean * rec_params.DISCOVERY_TRANSIENT_DAMP,
                                       rec_params.PARAMS_BY_NAME["facet_gain"].default,
                                       rec_params.PARAMS_BY_NAME["facet_mult_min"].default,
                                       rec_params.PARAMS_BY_NAME["facet_mult_max"].default)
    return max(rec_params.GENRE_MIN, min(rec_params.GENRE_MAX, permanent * standing * tmult))


def _audio_tilt_boost(store, now, idx, content_vecs=None, content_snapshot=None, consumed_plays=None):
    """Per-row alignment to the recent-listening audio tilt, including its fading magnitude
    (#45), aligned to V rows via `idx` (key -> row). None when there is no audio tilt or no content
    vectors built. A candidate without a content vector contributes 0, so the term degrades gracefully
    as audio coverage rises rather than being all-or-nothing.

    `content_vecs` (a (keys, CV, cidx) triple) overrides the source: warm callers leave it None and get
    the library content vectors; the cold path passes the discovered-content vectors, whose keys are
    out-of-corpus and so absent from the library store."""
    exclude = {'consumed_plays': consumed_plays} if consumed_plays else {}
    if content_vecs is None or content_snapshot is not None:
        if content_snapshot is None:
            library = store.memoized_read(('audio-tilt-vectors',),
                lambda: vectors.load_content_vectors(store, snapshot=store.rec_model.content_generation()))
        else:
            library = vectors.load_content_vectors(store, snapshot=content_snapshot)
        atilt = transient.audio_centroid_tilt(store, now, content_vecs=library, **exclude)
        content_vecs = library if content_vecs is None else content_vecs
    else:
        atilt = transient.audio_centroid_tilt(store, now, **exclude)
    if atilt is None:
        return None
    return audio_alignment(idx, content_vecs, atilt)


def audio_alignment(idx, content_vecs, tilt):
    _keys, CV, cidx = content_vecs
    if CV is None:
        return None
    boost = np.zeros(len(idx))
    matched_r, matched_ci = [], []
    for k, r in idx.items():
        ci = cidx.get(k)
        if ci is not None:
            matched_r.append(r)
            matched_ci.append(ci)
    if matched_r:
        boost[matched_r] = CV[matched_ci] @ tilt
    return boost


def _mood_components(scores, store, now, V, idx, content_vecs=None, evidence_vecs=None,
                     content_snapshot=None, *, include_audio=True):
    """Return the exact additive vector-score components used by `_apply_mood`.

    `evidence_vecs` optionally supplies (V, idx) for producing collaborative/session tilts,
    independently of the candidates being scored. Both must use the same embedding space.
    """
    evidence_V, evidence_idx = (V, idx) if evidence_vecs is None else evidence_vecs
    current, st = layers.track_tilts(store, now, evidence_V, evidence_idx)
    consumed = set()
    if (current is not None or st is not None) and hasattr(store, 'history'):
        observations = layers.layer_plays(store, now)
        if current is not None:
            consumed.update(observations.current.items())
        if st is not None:
            consumed.update((observations.earlier_today() if current is not None else observations.today).items())
        consumed = {(key, at) for key, at in consumed if key in evidence_idx}
    exclude = {'consumed_plays': consumed} if consumed else {}
    tilt = transient.centroid_tilt(store, now, evidence_V, evidence_idx, **exclude)
    session_alpha = rec_params.get_param(store, "session_alpha") if st is not None else 0.
    # TODO: normalize this legacy 0–2 strength alongside play/like weights in transient.py.
    # 0 disables this boost; 1 is not neutral (default 0.30). The UI maps it to 0–100%
    # influence strength, not a share of picks; any range cleanup must migrate saved values.
    w = rec_params.get_param(store, "audio_transient_w") if include_audio else 0.
    boost = _audio_tilt_boost(store, now, idx, content_vecs=content_vecs,
                             content_snapshot=content_snapshot, **exclude) if w > 0 else None
    return mood_components_from_inputs(scores, V, tilt, st,
        recent_weight=rec_params.get_param(store, 'mood_alpha') if tilt is not None else 0.,
        session_alpha=session_alpha, audio_boost=boost, audio_weight=w, now_tilt=current,
        now_gain=rec_params.get_param(store, 'now_gain') if current is not None else 0.)


def mood_components_from_inputs(scores, V, tilt, session_tilt, *,
                                recent_weight, session_alpha, audio_boost, audio_weight, now_tilt=None, now_gain=0.):
    base = np.asarray(scores, dtype=np.float64)
    components = {'durable': base.copy(), 'transient': np.zeros(len(base)),
                  'session': np.zeros(len(base)), 'now': np.zeros(len(base)),
                  'audio': np.zeros(len(base))}
    if tilt is not None or session_tilt is not None or now_tilt is not None:
        normalized = V / (np.linalg.norm(V, axis=1, keepdims=True) + _NORM_EPS)
        if tilt is not None:
            components['transient'] = recent_weight * (normalized @ tilt)
        if session_tilt is not None:
            components['session'] = session_alpha * (normalized @ session_tilt)
        if now_tilt is not None:
            components['now'] = now_gain * (normalized @ now_tilt)
    if audio_boost is not None:
        components['audio'] = audio_weight * audio_boost
    components["combined"] = sum(components.values())
    return components


def _apply_mood(scores, store, now, V, idx, content_vecs=None, evidence_vecs=None,
                content_snapshot=None):
    """Blend listening and transient tilts into per-track scores.
    #85: each transient tilt decays internally, per event, on
    its own wall clock (see transient.decay_weight); there is no separate external staleness relax here
    any more, so this just adds the (already-decayed) tilts straight in.

    #88: three tilts from the same recent stream (plays/likes/mood), each at its own timescale, blended
    alongside one another: the transient collaborative centroid tilt (co-listen space, days half-lives),
    the SESSION tilt (layers.session_tilt, same collaborative space, hours half-life: the current
    listening session's carry-over), and the audio centroid tilt (#45, the content space), so ranking
    can lean toward the SOUND (tempo/energy/mood) of what you have been playing, not only its
    genre/era/artist facets. They apply independently: a candidate missing one space simply skips that
    term, and the audio tilt can still fire for recent plays that have a content vector but no
    collaborative one.

    `content_vecs` selects the audio tilt's content-vector source: warm callers leave it None (library
    vectors); the cold path passes the discovered-content vectors so out-of-corpus tracks get the tilt.
    `evidence_vecs` supplies the collaborative evidence corpus when it differs from the candidates.
    """
    return _mood_components(scores, store, now, V, idx, content_vecs, evidence_vecs,
                            content_snapshot)["combined"]


def personalized_track_components(store, taste, matrix, index, now, *, content_only=False,
                                  content_listening=False, evidence_vecs=None, content_vecs=None,
                                  content_snapshot=None, mix_listening=None):
    """Score recordings with the available taste and listening inputs."""
    base = taste.allocated_scores(matrix) if taste else np.zeros(len(matrix))
    if mix_listening is not None:
        space = 'content' if content_only else 'collaborative'
        tilt = mix_listening.direction(space, now, matrix.shape[1])
        weight = 0. if content_only else rec_params.get_param(store, 'audio_transient_w')
        boost = None
        if weight and 'content' in mix_listening.spaces:
            if content_vecs is None:
                content_vecs = vectors.load_content_vectors(store, snapshot=content_snapshot)
            content_matrix = content_vecs[1]
            if content_matrix is not None:
                direction = mix_listening.direction('content', now, content_matrix.shape[1])
                if direction is not None:
                    boost = audio_alignment(index, content_vecs, direction)
        return mood_components_from_inputs(base, matrix, None, None, recent_weight=0., session_alpha=0.,
            audio_boost=boost, audio_weight=weight, now_tilt=tilt, now_gain=1.)
    if not content_only or content_listening:
        # The content-space listening tilts already align against these rows.
        # The cross-space audio term is only used for collaborative scores.
        return _mood_components(base, store, now, matrix, index, content_vecs, evidence_vecs,
                                content_snapshot, include_audio=not content_only)
    return {'combined': base}


@dataclass(frozen=True)
class ScoredSpace:
    """Population-wide personal scores and compact state needed for subset explanations."""
    keys: tuple[str, ...]
    index: dict[str, int]
    scores: dict[str, float]
    rank_base: dict[str, float]
    components: dict[str, np.ndarray]
    axis_state: dict | None
    axis_centers: dict[str, float | None] | None
    axis_cap: float
    taste: object
    top_order: tuple[str, ...]


def score_space(store, taste, keys, V, idx, now, *, content_only=False, content_listening=False,
                content_snapshot=None, mix_listening=None) -> ScoredSpace:
    """Compute exact full-population scores without constructing full-population trace dicts."""
    components = personalized_track_components(
        store, taste, V, idx, now,
        content_only=content_only, content_listening=content_listening,
        content_snapshot=content_snapshot, mix_listening=mix_listening,
    )
    combined = {keys[i]: float(components["combined"][i]) for i in range(len(keys))}
    recent = {} if mix_listening is not None else None
    inputs = _axis_inputs(store, keys, now=now, recent=recent)
    cap = float(rec_params.get_param(store, "axis_weight_cap"))
    if inputs is None:
        axis_state, axis_centers, rank_base, final = None, None, combined, combined
    else:
        mult, axis_centers = _compute_axis_weights(inputs, with_details=False, with_centers=True)
        axis_state = _axis_state(inputs)
        rank_base = vector_math.percentile_scores(combined)
        final = {k: rank_base[k] * min(cap, mult.get(k, 1.0)) for k in combined}
    top_order = tuple(sorted(final, key=lambda key: -final[key]))
    return ScoredSpace(
        keys=tuple(keys), index=dict(idx), scores=final, rank_base=rank_base,
        components=components, axis_state=axis_state, axis_centers=axis_centers,
        axis_cap=cap, taste=taste, top_order=top_order,
    )


def _audio_coverage_subset(store, keys):
    if hasattr(store.rec_query, 'audio_feature_keys'):
        return store.rec_query.audio_feature_keys(keys)
    return store.memoized_read(('track-audio-coverage',), lambda: set(store.rec_query.track_audio_features()))


def traces_for_keys(store, scored: ScoredSpace, subset_keys) -> dict[str, dict]:
    """Construct exact per-key decision traces ONLY for `subset_keys`."""
    wanted = [key for key in dict.fromkeys(subset_keys) if key in scored.index]
    if not wanted:
        return {}
    axis_details = axis_details_for_subset(store, wanted, scored.axis_state, scored.axis_centers)
    audio_keys = _audio_coverage_subset(store, wanted)
    cap = scored.axis_cap
    components = scored.components
    traces = {}
    for key in wanted:
        i = scored.index[key]
        axis = axis_details.get(key, {"axes": {}, "raw_product": 1.0, "breadth": 1.0})
        traces[key] = {
            "durable": float(components["durable"][i]),
            "contexts": [],
            "transient_delta": float(components["transient"][i]),
            "session_delta": float(components["session"][i]),
            "now_delta": float(components["now"][i]),
            "audio_delta": float(components["audio"][i]),
            "combined": float(components["combined"][i]),
            "rank_base": float(scored.rank_base[key]),
            "axes": axis["axes"], "axis_labels": {
                "genre": axis.get("genre"), "era": axis.get("era"),
                "artist": axis.get("artist"), "popularity": axis.get("popularity_band")},
            "metadata_present": {**axis.get("metadata_present", {}),
                                 "audio": key in audio_keys},
            "breadth": float(axis.get("breadth", 1.0)),
            "axis_product": float(axis.get("raw_product", 1.0)),
            "axis_applied": float(min(cap, axis.get("raw_product", 1.0))),
            "axis_cap": float(cap), "final": float(scored.scores[key]),
        }
    return traces


def attach_context_contributions(store, taste, items, *, vectors=None, index=None):
    """Populate `trace['contexts']` ONLY for displayed items, loading vectors by key when needed."""
    if not taste or not items:
        return
    need = [item for item in items if item.trace is not None]
    if not need:
        return
    if vectors is not None and index is not None:
        for item in need:
            row = index.get(item.key)
            if row is None:
                continue
            contributions = taste.context_contributions(vectors[row])
            order = np.argsort(-contributions)[:3]
            item.trace['contexts'] = [{'name': taste.titles[i], 'contribution': float(contributions[i])}
                                      for i in order if contributions[i] > 0]
        return
    rows = store.rec_model.vectors_by_keys([item.key for item in need])
    for item in need:
        raw = rows.get(item.key)
        if raw is None:
            continue
        vec = np.frombuffer(raw, dtype=np.float32)
        contributions = taste.context_contributions(vec)
        order = np.argsort(-contributions)[:3]
        item.trace['contexts'] = [{'name': taste.titles[i], 'contribution': float(contributions[i])}
                                  for i in order if contributions[i] > 0]


class LazyTraces(Mapping):
    """On-demand trace mapping backed by a ScoredSpace so explain callers trace only accessed keys."""

    def __init__(self, store, scored: ScoredSpace, initial=None):
        self._store = store
        self._scored = scored
        self._cache = dict(initial or {})

    def __getitem__(self, key):
        if key not in self._scored.index:
            raise KeyError(key)
        trace = self._cache.get(key)
        if trace is None:
            built = traces_for_keys(self._store, self._scored, (key,))
            trace = built[key]
            self._cache[key] = trace
        return trace

    def __contains__(self, key):
        return key in self._scored.index

    def __iter__(self):
        return iter(self._scored.index)

    def __len__(self):
        return len(self._scored.index)


def score_with_traces(store, taste, keys, V, idx, now):
    """Production warm-track scorer plus an exact, per-key decision trace.

    This is used only by the Taste live sample. It shares the same component producers and axis
    multipliers as normal serving; the returned final scores are contract-tested against the lean
    production path so transparency cannot become a parallel scoring implementation.
    """
    components = personalized_track_components(store, taste, V, idx, now)
    combined = {keys[i]: float(components["combined"][i]) for i in range(len(keys))}
    weighted = _axis_weights_for(store, keys, now=now, with_details=True)
    if weighted is None:
        mult, axis_details, final, ranked_base = None, {}, combined, combined
    else:
        mult, axis_details = weighted
        ranked_base = vector_math.percentile_scores(combined)
        cap = rec_params.get_param(store, "axis_weight_cap")
        final = {k: ranked_base[k] * min(cap, mult.get(k, 1.0)) for k in combined}
    traces = {}
    audio_keys = store.memoized_read(('track-audio-coverage',), lambda: set(store.rec_query.track_audio_features()))
    cap = rec_params.get_param(store, "axis_weight_cap")
    for i, key in enumerate(keys):
        axis = axis_details.get(key, {"axes": {}, "raw_product": 1.0, "breadth": 1.0})
        traces[key] = {
            "durable": float(components["durable"][i]),
            "contexts": [],
            "transient_delta": float(components["transient"][i]),
            "session_delta": float(components["session"][i]),
            "now_delta": float(components["now"][i]),
            "audio_delta": float(components["audio"][i]),
            "combined": float(components["combined"][i]),
            "rank_base": float(ranked_base[key]),
            "axes": axis["axes"], "axis_labels": {
                "genre": axis.get("genre"), "era": axis.get("era"),
                "artist": axis.get("artist"), "popularity": axis.get("popularity_band")},
            "metadata_present": {**axis.get("metadata_present", {}),
                                 "audio": key in audio_keys},
            "breadth": float(axis.get("breadth", 1.0)),
            "axis_product": float(axis.get("raw_product", 1.0)),
            "axis_applied": float(min(cap, axis.get("raw_product", 1.0))),
            "axis_cap": float(cap), "final": float(final[key]),
        }
    return final, traces
