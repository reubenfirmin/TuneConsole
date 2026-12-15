"""Generated-playlist recipes: roll a Home theme, build a Clusters mix recipe (#15), and theme-filter
candidates onto the rolled theme. The recipe records what a generated playlist IS so it can be re-run."""
import random
import zlib
from collections import Counter
from copy import deepcopy
from yt_playlist.util.version_policy import VersionPolicy

from yt_playlist.rec import journeys, musical_character, rec_params, score_weights, transient
from yt_playlist.rec.ordering import _field
from yt_playlist.rec.taste_analysis import era_distribution, taste_breadth


# What each lane's tracks ARE to you - the relationship, which the content clause can't express.
_LANE_LEAD = {
    "wheelhouse": "Songs close to what you play most",
    "explore": "Songs you own but hardly ever play",
    "comfort": "Favorites you haven't reached for lately",
    "fresh": "Songs you don't own yet that fit your taste",
    # The temporal card is already a date band (Throwback / Time Flies / Recent Picks), so its lead
    # stays about the relationship and lets the era clause name the years.
    "temporal": "Songs from your library",
    "onboard_library": "Songs from your library",
    "onboard_radio": "Radio picks around your taste",
}
_DEFAULT_LEAD = "Songs picked for you"
_GENRE_FLOOR = 0.22      # a genre has to be at least this much of the card to be worth naming
_ERA_FLOOR = 0.25        # likewise a decade
_MOSTLY = 0.65           # one genre this dominant is described as "mostly X"
_COVERAGE = 0.4          # skip a clause unless this much of the card carries that data at all
# A facet has to be at least this much of your listening to be worth building a card around. The tail
# of a genre distribution is mostly bad tags carried in by one track ("other:dj", "other:likedis
# auto"), and avoiding the big families - which is what makes a row of cards differ - pushes rolls
# straight into it. Ignored if nothing clears the bar, so a thin library still rolls something.
_THEME_MIN_SHARE = 0.02


def _top_shares(counts, floor, limit=2, total=None):
    """The (name, share) pairs worth naming: biggest first, each at least `floor` of the whole."""
    total = total if total is not None else sum(counts.values())
    if not total:
        return []
    ranked = [(name, n / total) for name, n in counts.most_common() if name]
    return [(name, share) for name, share in ranked[:limit] if share >= floor]


def _join(names):
    return names[0] if len(names) == 1 else " and ".join(names)


def theme_counts(store, items, *, catalog=None):
    """Genre and decade counts behind the displayed description and the Home offer audit.
    Keep their metadata fallbacks identical so the audit explains what the user saw."""
    catalog = catalog if catalog is not None else {
        'artists': store.rec_query.artist_genre_years_for(
            [_field(item, 'artist') or '' for item in items if not _field(item, 'genre')]),
        'decades': store.rec_query.track_decades([
            _field(item, 'key') or '' for item in items if not _field(item, 'year')])}
    return theme_count_values(items, catalog)


def theme_count_values(items, catalog):
    genres = Counter()
    by_artist = catalog['artists']
    for it in items:
        g = (_field(it, "genre") or "").strip()
        if not g:
            # Fall back to what this ARTIST's other tracks are tagged as. Enrichment runs behind the
            # library and doesn't reach the discovery pool at all, so the Fresh card is mostly
            # untagged tracks by artists you already own - and an artist's genre is a fair thing to
            # attribute to their song, where inventing one wouldn't be.
            g = (by_artist.get(_field(it, "artist") or "") or {}).get("genre") or ""
        if g:
            genres[g.strip().lower()] += 1
    # Decades come from the library, except for tracks that aren't IN the library: the Fresh card's
    # proposals carry their own year, and are the whole reason that fallback exists.
    from_library = catalog['decades']
    decades = Counter()
    for it in items:
        own = _field(it, "year")
        d = (str(int(own) // 10 * 10) if own else None) or from_library.get(_field(it, "key") or "")
        if d:
            decades[d] += 1
    return genres, decades


def theme_sentence(store, model, items, *, counts=None) -> str:
    """Describe the actual card's framing, genres and eras, rather than its intended recipe.
    Clauses are dropped when too few tracks carry metadata or no genre/decade dominates."""
    counts = theme_counts(store, items) if counts is None and items else counts
    return sentence_values(model, items, counts)


def sentence_values(model, items, counts):
    lead = _LANE_LEAD.get(model, _DEFAULT_LEAD)
    if not items:
        return lead + "."
    genres, decades = counts
    # Shares describe the whole card, including unknown tags. Sparse metadata cannot justify
    # "mostly trance", and two 2010s songs among six decades cannot describe the card's era.
    covered = lambda counts: sum(counts.values()) >= _COVERAGE * len(items)   # noqa: E731

    parts = [lead]
    named = _top_shares(genres, _GENRE_FLOOR, total=len(items)) if covered(genres) else []
    if named:
        # One genre carrying most of the card is "mostly X" even when a second scrapes the floor:
        # naming both would imply a balance ("trance and ambient" for three trance and one ambient).
        if named[0][1] >= _MOSTLY:
            parts.append(f"mostly {named[0][0]}")
        else:
            qualifier = "with " if sum(share for _, share in named) < 1 else ""
            parts.append(qualifier + _join([n for n, _ in named]))
    eras = _top_shares(decades, _ERA_FLOOR, total=len(items)) if covered(decades) else []
    era_share = sum(share for _, share in eras)
    if era_share >= _MOSTLY:
        tail = _join([f"{d}s" for d, _ in sorted(eras, key=lambda e: e[0])])
        parts.append(f"{'mostly ' if era_share < 1 else ''}from the {tail}")
    return (", ".join(parts[:2]) + (" " + parts[2] if len(parts) > 2 else "")) + "."


def theme_cue(note):
    """Extract the genre and era clause from a theme sentence for playlist titles."""
    detail = (note or "").partition(", ")[2].removesuffix(".")
    if not detail:
        return ""
    return detail if detail.startswith(("with ", "from ", "mostly from ")) else "with " + detail


def theme_heading(store, model, items):
    """A short mix title, with supporting facts kept out of the headline."""
    genres, decades = theme_counts(store, items)
    return heading_values(model, items, genres, decades)


def heading_values(model, items, genres, decades):
    total = len(items)
    named = (_top_shares(genres, _GENRE_FLOOR, total=total)
             if sum(genres.values()) >= _COVERAGE * total else [])
    # Unknown tags count against coverage. A few tagged songs cannot name the whole mix.
    if named and named[0][1] >= _MOSTLY:
        genre = named[0][0]
    elif sum(share for _, share in named) >= _MOSTLY:
        genre = _join([name for name, _ in named])
    else:
        genre = None
    titles = {
        'wheelhouse': f'More {genre} to get lost in' if genre else 'More of what you love',
        'explore': f'Rediscover your {genre}' if genre else 'Worth another listen',
        'comfort': f'Back to your {genre} favorites' if genre else 'Back to your favorites',
        'fresh': f'Find your next {genre} favorite' if genre else 'Find your next favorite',
    }
    context = []
    if named and not genre:
        context.append('With ' + _join([name for name, _ in named]))
    eras = _top_shares(decades, _ERA_FLOOR, total=total)
    share = sum(value for _, value in eras)
    if share >= _MOSTLY:
        years = _join([f'{decade}s' for decade, _ in sorted(eras)])
        context.append(f'{"mostly " if share < 1 else ""}from the {years}')
    detail = ', '.join(context)
    return {'name': titles.get(model, 'Picked for you'),
            'context': detail[:1].upper() + detail[1:] if detail else None}


def pool_facets(store, items, min_tracks=3):
    """The genre-family and decade distributions of the candidates a card can actually draw from.

    A theme has to be rollable from THIS pool, not from your library at large: "From your catalog" is
    your under-played tail, which can be 77% one genre while your overall taste is nothing like that.
    Rolling against the global distribution asks for jazz from a pool that holds none, the filter
    finds no match, and the card fills with the pool's dominant genre - the same card every time,
    whatever the theme said. Families with fewer than `min_tracks` are dropped: a theme that can only
    fill one slot is not a theme."""
    fams, eras = Counter(), Counter()
    items = list(items)
    genre_axes = store.genres.feature_axes(_field(it, 'genre') for it in items)
    return pool_facet_values(items, genre_axes, min_tracks)


def pool_facet_values(items, genre_axes, min_tracks=3):
    fams, eras = Counter(), Counter()
    for it in items:
        genre = _field(it, "genre") or ""
        if genre:
            fams[genre_axes[genre][0]] += 1
        year = _field(it, "year")
        if year:
            eras[str(int(year) // 10 * 10)] += 1
    def _shares(counts):
        kept = {k: n for k, n in counts.items() if k and n >= min_tracks}
        total = sum(kept.values())
        return {k: n / total for k, n in kept.items()} if total else {}
    return _shares(fams), _shares(eras)


def roll_recipe(store, model, seed=None, now=None, avoid=None, dists=None, leans=None,
                *, ordering_only=False) -> dict:
    """Roll a per-playlist theme. Preference-weighted by your play distribution × permanent axis
    weights × the live transient facet leans, so common facets come up often, a muted facet never
    rolls, and a fresh 'less house' makes house roll less in the very next generation.

    `dists` is (genre_shares, era_shares) to roll from - normally the candidate pool's own mix (see
    pool_facets), so the theme is something this card can actually serve. Falls back to the whole
    library's distribution.

    `avoid` ({"genres": {...}, "eras": {...}}) holds facets a SIBLING card has already taken this
    render. A row of four cards all rolling the same theme is the common case for a focused library
    - the weighting that makes trance likely for one card makes it likely for all of them - and it
    wastes the row: which card you reach for is only signal if the cards differ. Avoidance is a
    preference, not a rule: if it would leave nothing to roll, the facet rolls unrestricted."""
    if dists == ({}, {}) and leans == {}:
        # An explicit Vibe already picked the tracks. Reuse the weights for
        # the journey and recipe without reading genre and era steering.
        weights = store.memoized_read(('vibe-journey-weights', now),
            lambda: store.rec_model.get_weights(now=now,
                revert_halflife_d=rec_params.get_param(store, 'weight_revert_halflife_d')))
        return recipe_values(model, seed, avoid, dists, weights, {}, 0., 1., 1., ordering_only=ordering_only)
    avoid = avoid or {}
    # With a positive lower bound, recent facets cannot change whether a theme
    # consumes its random draw. Completed Vibe cards retain only journey and DJ.
    if leans is None and ordering_only and rec_params.get_param(store, "facet_mult_min") > 0:
        leans = {}
    if leans == {}:
        preferences = store.memoized_read(('recipe-facet-preferences', now),
            lambda: score_weights.facet_preferences(store, now, recent={}))
    else:
        preferences = score_weights.facet_preferences(store, now, recent=leans)

    if dists is None:
        if ordering_only:
            dists = store.memoized_read('recipe-facet-keys', store.rec_query.recipe_facet_keys)
        else:
            dists = store.memoized_read('recipe-play-distributions',
                lambda: (taste_breadth(store)['families'], dict(era_distribution(store))))
    return recipe_values(model, seed, avoid, dists, preferences.weights, preferences.recent, *preferences.parameters,
                         ordering_only=ordering_only)


def recipe_values(model, seed, avoid, dists, weights, leans, fgain, fmin, fmax, *, ordering_only=False):
    rng, avoid = random.Random(seed), avoid or {}

    def pick(dist, prefix):
        items = [(k, share * weights.get(f"{prefix}:{k}", 1.0)
                     * transient.facet_multiplier(leans.get(f"{prefix}:{k}", 0.0), fgain, fmin, fmax))
                 for k, share in dist.items()]
        items = [(k, w) for k, w in items if w > 0]
        real = [(k, w) for k, w in items if dist.get(k, 0.0) >= _THEME_MIN_SHARE]
        items = real or items           # nothing substantial enough: take what there is
        taken = avoid.get("genres" if prefix == "genre" else "eras") or set()
        fresh = [(k, w) for k, w in items if k not in taken]
        items = fresh or items          # everything taken already: roll unrestricted rather than fail
        if not items:
            return None
        r = rng.random() * sum(w for _, w in items)
        acc = 0.0
        for k, w in items:
            acc += w
            if r <= acc:
                return k
        return items[-1][0]

    genre_dist, era_dist = dists
    genre = pick(genre_dist, "genre")
    era = pick(era_dist, "era")
    # Fresh playlists are unowned proposals with no plays/recency, so data-dependent journeys
    # (rediscovery, deep dive, eras…) have no signal to order by. Keep them a straight shuffle.
    journey = "shuffle" if model == "fresh" else (pick(dict.fromkeys(journeys.JOURNEYS, 1.0), "journey") or "shuffle")
    dj = {"stickiness": round(rng.random(), 2), "seed": rng.randint(0, 2**31 - 1)}
    if ordering_only:
        return {'journey': journey, 'dj': dj}
    facets = {}
    if genre:
        facets["genres"] = [genre]
    if era:
        facets["eras"] = [era]
    axis = {a: w for a, w in weights.items() if a.split(":", 1)[0] in ("genre", "era", "artist")}
    return {"model": model, "facets": facets, "params": {}, "journey": journey,
            "dj": dj,
            "weights": axis}


def cluster_recipe(store, keep_keys, seed_labels=(), allow_families=(), journey="auto"):
    """Recipe + DJ-journey ordering for a saved Clusters mix (#15). model='cluster' gives the
    Generated playlist its own tunable type: the standard feedback panel applies, with a 'Made from'
    line built from the seeds you used, the genre families you restricted to (#29), and the genres /
    eras actually present; the chosen `journey` orders the tracks and makes the Flow lever real.

    `journey` is the user's DJ-Journey pick from the save bar; 'auto' (or anything unknown) ⇒ the
    'energy_arc' default. Unlike Home recipes this isn't theme-rolled. It just records what the
    cluster IS. Returns (recipe, ordered_keys); ordering is deterministic so a re-save lands the same."""
    if not getattr(store, '_read_only', False) and not store._lock.held_by_current_thread:
        with store.read_view() as reader:
            return cluster_recipe(reader, keep_keys, seed_labels, allow_families, journey=journey)
    journey = journey if journey in journeys.JOURNEYS else "energy_arc"
    keys = [k for k in dict.fromkeys(keep_keys) if k]
    dao = store.rec_query
    genres, decades = dao.track_genres_and_decades(keys)
    genre_axes = store.genres.feature_axes(genres.values())
    lastp, plays = dao.track_last_played(keys), dao.play_counts()
    credits = dao.artist_memberships(keys)
    labels = dao.track_artists(key for key in keys if not credits.get(key))
    meta = {key: {'artist': labels.get(key, ''), 'artist_ids': credits.get(key)} for key in keys}
    arc = musical_character.arc_energies(keys, musical_character.load(store, keys))
    return cluster_values(keys, seed_labels, allow_families, journey, genres, decades, genre_axes,
                          lastp, plays, meta, arc)


def cluster_values(keys, seed_labels, allow_families, journey, genres, decades, genre_axes, lastp, plays, meta, arc,
                   *, version_policy: VersionPolicy | None = None):
    fam_count, era_count = {}, {}
    for k in keys:
        if k in genres:
            fam = genre_axes.get(genres[k], ('', None))[0]
            fam_count[fam] = fam_count.get(fam, 0) + 1
        if k in decades:
            era_count[decades[k]] = era_count.get(decades[k], 0) + 1
    facets = {}
    if seed_labels:
        facets["artists"] = list(dict.fromkeys(seed_labels))[:4]
    fams = list(dict.fromkeys(allow_families)) or \
        [f for f, _ in sorted(fam_count.items(), key=lambda x: -x[1])[:3]]
    if fams:
        facets["genres"] = fams
    eras = [d for d, _ in sorted(era_count.items())][:3]            # chronological decades present
    if eras:
        facets["eras"] = eras
    seed = zlib.crc32("|".join(keys).encode()) & 0x7FFFFFFF

    def feat(k):
        g = genres.get(k, "")
        return {"artist": (meta.get(k) or {}).get("artist", ""), "genre": g,
                'artist_ids': (meta.get(k) or {}).get('artist_ids'),
                "family": genre_axes.get(g, ('', None))[0],
                "energy": arc.get(k, .5), "decade": decades.get(k),
                "plays": plays.get(k, 0), "recency": lastp.get(k, 0.0)}

    order = journeys.journey_order(keys, journey, seed, feat)
    recipe = {"model": "cluster", "facets": facets, "journey": journey,
              "params": {"seeds": list(seed_labels), "genre_whitelist": list(allow_families)},
              "dj": {"stickiness": 0.0, "seed": seed}, "weights": {},
              "musical_version": musical_character.VERSION}
    if version_policy is not None:
        recipe['version_policy'] = deepcopy(version_policy)
    return recipe, order


def theme_filter(store, items, facets, limit=None):
    """Focus a model's candidate items on the rolled theme: items whose genre family / decade match
    the recipe come first, the rest follow (so the card still fills if the theme is thin).

    Works for ForYouItems AND plain dicts (the Fresh card's proposals), and reads the genre/year an
    item CARRIES before falling back to the library. It used to do neither - it reached for `.key`
    with getattr, which is empty on a dict, and looked every genre up in the library, which knows
    nothing about an out-of-corpus track. So Fresh rolled a theme and then ignored it, every time."""
    items = list(items)
    if not facets.get('genres') and not facets.get('eras'):
        return items
    genre_keys = [key for item in items if not _field(item, 'genre') and (key := _field(item, 'key'))]
    year_keys = [key for item in items if not _field(item, 'year') and (key := _field(item, 'key'))]
    dao = store.rec_query
    genres = dao.track_genres(genre_keys) if genre_keys else {}
    decades = dao.track_decades(year_keys) if year_keys and facets.get('eras') else {}
    genre_axes = store.genres.feature_axes(
        (_field(i, 'genre') or '') or genres.get(_field(i, 'key') or '', '') for i in items)
    return filter_values(items, facets, genres, decades, genre_axes, limit)


def filter_values(items, facets, genres, decades, genre_axes, limit=None):
    fam_want, era_want = set(facets.get('genres', [])), set(facets.get('eras', []))

    def facets_of(i):
        key = _field(i, "key") or ""
        genre = (_field(i, "genre") or "") or genres.get(key, "")
        year = _field(i, "year")
        decade = (str(int(year) // 10 * 10) if year else None) or decades.get(key)
        return (genre_axes[genre][0] if genre else None), decade

    def matches(i):
        fam, decade = facets_of(i)
        return ((not fam_want) or (fam in fam_want)) and ((not era_want) or (decade in era_want))

    hit = [i for i in items if matches(i)]
    miss = [i for i in items if not matches(i)]
    out = hit + miss
    return out[:limit] if limit else out
