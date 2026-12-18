"""Calculate facet, group and discovery weights for ranking and Taste explanations."""
from dataclasses import dataclass
import math
import time

import numpy as np

from yt_playlist.composition import listening_composition as layers
from yt_playlist.rec import group_viz, mix_tuning, rec_params, transient, vector_math
from yt_playlist.rec.taste_analysis import taste_breadth
from yt_playlist.repos import live_group_queries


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


def _axis_inputs(store, keys, now=None, *, metadata=None, recent=None, controls_only=False):
    """Acquisition: every store-derived input `_compute_axis_weights` needs to score `keys`.
    None when every factor is neutral (permanent weights, leans and breadth all no-op), so the
    caller can skip scoring entirely."""
    now = time.time() if now is None else now
    if controls_only:
        # Learned facet weights and recent musical similarity are not listener evidence.
        from yt_playlist.core.rec_model_policy import effective
        half = rec_params.get_param(store, 'weight_revert_halflife_d')
        w = {axis: effective(axis, row, now, half) for axis, row in store.rec_model.weight_records().items()}
        w.update({axis: value for axis, value in store.rec_model.get_session_weights(now).items()
                  if w.get(axis) != 0.})
        standing = {} if mix_tuning.expiry(store, now)['ordinary'] else store.rec_model.get_leans()
        leans = {}
        parameters = tuple(rec_params.get_param(store, name)
                           for name in ('facet_gain', 'facet_mult_min', 'facet_mult_max'))
    else:
        facets = facet_preferences(store, now, recent=recent)
        w, standing, leans, parameters = facets.weights, facets.standing, facets.recent, facets.parameters
    gw = {a[len("genre:"):]: v for a, v in w.items() if a.startswith("genre:")}
    ew = {a[len("era:"):]: v for a, v in w.items() if a.startswith("era:")}
    aw = {a[len("artist:"):]: v for a, v in w.items() if a.startswith("artist:")}
    pw = {a[len("pop:"):]: v for a, v in w.items() if a.startswith("pop:")}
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
               fparams=parameters, genre_axes=genre_axes)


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


def _raw_axis_values(k, *, genres, decades, artists, pops, genre_axes, gw, ew, aw, pw,
                     standing, leans, bfac, pop_min, fparams, lo, hi):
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
    return (
        fam, sub, dec, art, pop_band, breadth,
        max(lo, min(hi, gm)), max(lo, min(hi, em)),
        max(lo, min(hi, am)), max(lo, min(hi, pm)),
        fam is not None, dec is not None, bool(art),
    )


def _center_axis(value, present, center):
    """Center a known positive axis multiplier while leaving missing or muted values exact."""
    if center is None:
        return value
    if not present:
        return 1.0
    return value / center if value > 0 else value


def _evaluate_axis_rows(keys, *, genres, decades, artists, pops, genre_axes, state,
                        centers=None, with_details=False):
    gw, ew, aw, pw = state["gw"], state["ew"], state["aw"], state["pw"]
    leans, standing, bfac = state["leans"], state["standing"], state["bfac"]
    pop_min, fparams = state["pop_min"], state["fparams"]
    lo, hi = rec_params.GENRE_MIN, rec_params.GENRE_MAX

    raw = [
        (k, *_raw_axis_values(
            k, genres=genres, decades=decades, artists=artists, pops=pops, genre_axes=genre_axes,
            gw=gw, ew=ew, aw=aw, pw=pw, standing=standing, leans=leans, bfac=bfac,
            pop_min=pop_min, fparams=fparams, lo=lo, hi=hi,
        ))
        for k in keys
    ]
    if centers is None:
        gm_vals = [row[7] for row in raw]
        em_vals = [row[8] for row in raw]
        am_vals = [row[9] for row in raw]
        g_pres = [row[11] for row in raw]
        e_pres = [row[12] for row in raw]
        a_pres = [row[13] for row in raw]
        gc = None if all(g_pres) else _axis_center(gm_vals, g_pres)
        ec = None if all(e_pres) else _axis_center(em_vals, e_pres)
        ac = None if all(a_pres) else _axis_center(am_vals, a_pres)
        centers = {"genre": gc, "era": ec, "artist": ac}
    else:
        gc, ec, ac = centers["genre"], centers["era"], centers["artist"]

    mult = {}
    details = {} if with_details else None
    for k, fam, sub, dec, art, pop_band, breadth, gm, em, am, pm, g_pres, e_pres, a_pres in raw:
        gv = _center_axis(gm, g_pres, gc)
        ev = _center_axis(em, e_pres, ec)
        av = _center_axis(am, a_pres, ac)
        pv = pm
        product = gv * ev * av * pv
        mult[k] = product
        if with_details:
            axes = {"genre": gv, "era": ev, "artist": av, "popularity": pv}
            details[k] = {
                "axes": axes, "genre": fam, "subgenre": sub,
                "era": dec, "artist": art, "popularity_band": pop_band,
                "breadth": breadth, "raw_product": product,
                "metadata_present": {"genre": g_pres, "era": e_pres, "artist": a_pres, "popularity": True},
            }
    return mult, details, centers


def _compute_axis_weights(inputs, with_details=False, *, with_centers=False):
    """Pure: {key: genre_w * era_w * artist_w * pop_w} from already-acquired weights/leans/metadata
    (`inputs`, from `_axis_inputs`), where each axis weight is permanent x standing lean x the
    transient facet multiplier (live 'more/less this facet')."""
    mult, details, centers = _evaluate_axis_rows(
        inputs["keys"],
        genres=inputs["genres"], decades=inputs["decades"],
        artists=inputs["artists"], pops=inputs["pops"],
        genre_axes=inputs["genre_axes"], state=inputs,
        with_details=with_details,
    )
    if with_details:
        return mult, details
    if with_centers:
        return mult, centers
    return mult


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
    _, details, _ = _evaluate_axis_rows(
        keys,
        genres=genres, decades=decades, artists=artists, pops=pops,
        genre_axes=genre_axes, state=axis_state, centers=axis_centers,
        with_details=True,
    )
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
