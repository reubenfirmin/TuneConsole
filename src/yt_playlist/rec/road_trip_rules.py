"""Road Trip draft transitions and normalization.

Candidate acquisition belongs to road_trip_candidates, artist relationships to
road_trip_neighborhoods, balancing to road_trip_axes and allocation to road_trip_mix. This service
owns transitions over the road_trip_state JSON contract. Routes retain generation/job ownership,
persist through repos.road_trip and save playlists through library.executor.

Blend your taste-weighted tracks (the 'own' pool) with popular
tracks pulled from YouTube for other people's artists/genres (the 'other' pool), mixed to a target
ratio and cut to a target duration. Neither pool needs bespoke taste-model handling: the result is
materialized via playlist_generated.create_generated_playlist with the normal Generated group, which already
quarantines it from every taste signal and schedules it for GC.

The unit of work is a DRAFT (see repos/road_trip.py). The two sides are not symmetric:

  · YOURS is your whole collection, read from the library on every re-pick (~30ms of local SQL) and
    stratified by engagement - plays plus likes. There is no sample and so nothing to run out of:
    "make it 40% rock" is a question about your library, not about a lucky draw from it.
  · THEIRS is a bounded pool assembled over the network (YouTube pages, Deezer/Last.fm lookups), so
    it IS cached on the draft, grown in the background, and widened on demand when a slider asks for
    more than it holds.

Everything after the build - the mine/theirs mix, the familiarity lean, the genre and year bars,
crossing a slot out - re-picks with no network at all, which is what makes the panel feel live.

Picking is weighted-random (Efraimidis-Spirakis), not top-N, so the same recipe run four times gives
four different playlists: the seed is fresh per build, and the previous build's tracks are penalized.
"""
import math
import random
from dataclasses import dataclass, field
from copy import deepcopy
from yt_playlist.util.version_policy import VersionPolicy, VersionSelection, freshness_key

from yt_playlist.core.road_trip_contract import parse_youtube_artist_choice
from yt_playlist.rec import road_trip_axes, road_trip_candidates as candidates, road_trip_mix
from yt_playlist.rec.road_trip_candidates import other_cap, own_candidates
from yt_playlist.rec.road_trip_axes import canonical_genre
from yt_playlist.rec.road_trip_artists import artist_item, recipe_inputs, selected_artist
from yt_playlist.rec.road_trip_mix import _axis_genre, _bucket, _mix_source, _quota_weights
from yt_playlist.rec.road_trip_neighborhoods import ArtistNeighborhoods
from yt_playlist.rec.road_trip_ranking import TrackRanking, sample_order, source_id
from yt_playlist.rec.road_trip_state import DraftState, MAX_OTHER_POOL, ROW_FIELDS, draft_tracks, restat

AVG_TRACK_S = road_trip_mix.AVG_TRACK_S
POOL_SLACK = 3.0           # candidates per slot, so sliders/rerolls have somewhere to go
OWN_FACT_LOOKUPS = 45      # cap on Deezer lookups spent tagging your own untagged candidates


@dataclass(frozen=True)
class DraftInputs:
    own: list | None
    genre_axes: dict
    family_genres: dict
    version_policy: VersionPolicy | None = None
    ranking: TrackRanking = field(default_factory=TrackRanking)
    excluded: frozenset[str] = frozenset()
    version_keys: dict[str, str] = field(default_factory=dict)
    version_snapshot: VersionPolicy | None = None


def _neighborhoods(state: DraftState) -> ArtistNeighborhoods:
    inputs = state.get("inputs", {})
    return ArtistNeighborhoods(inputs.get("artists", []), inputs.get("genres", []),
                               state.setdefault("artist_contexts", {}), inputs.get("artist_refs", {}),
                               inputs.get("broad_genres", []))


def _pending_inputs(inputs):
    refs = inputs.get('artist_refs', {})
    return ([item for key in inputs['artists'] if key and (item := artist_item(key, refs))]
            + [{'kind': 'genre', 'name': genre} for genre in inputs['genres'] if genre]
            + [{'kind': 'genre', 'name': genre, 'broad': True, 'input_key': 'broad:' + canonical_genre(genre)}
               for genre in inputs.get('broad_genres', []) if canonical_genre(genre)])


def input_key(item):
    return item.get('input_key') or item.get('artist_key') or item['name']


def item_stage(item):
    if item.get('widen_key'):
        return 'widen'
    if item.get('related'):
        return 'related'
    return 'seeds'


def sync_build_progress(state, *, reset=False):
    """Keep build_progress aligned with the active stage without mixing stage denominators."""
    pending = state.get('pending') or []
    if pending:
        stage = item_stage(pending[0])
        remaining = sum(1 for item in pending if item_stage(item) == stage)
        bp = state.get('build_progress')
        if reset or not bp or bp.get('stage') != stage:
            state['build_progress'] = {'stage': stage, 'done': 0, 'total': remaining}
        else:
            done = int(bp.get('done', 0))
            state['build_progress'] = {'stage': stage, 'done': done, 'total': done + remaining}
    elif state.get('own_facts_left') and state.get('phase') == 'mine':
        state['build_progress'] = {
            'stage': 'mine',
            'done': 0,
            'total': min(int(state['own_facts_left']), OWN_FACT_LOOKUPS),
        }
    else:
        state['build_progress'] = None


def advance_build_progress(state, completed_item):
    """Advance progress for a completed pending item and switch cleanly on stage boundary."""
    stage = item_stage(completed_item)
    bp = state.get('build_progress')
    done = (int(bp.get('done', 0)) + 1) if (bp and bp.get('stage') == stage) else 1
    pending = state.get('pending') or []
    if pending:
        next_stage = item_stage(pending[0])
        remaining = sum(1 for item in pending if item_stage(item) == next_stage)
        if next_stage == stage:
            state['build_progress'] = {'stage': stage, 'done': done, 'total': done + remaining}
        else:
            state['build_progress'] = {'stage': next_stage, 'done': 0, 'total': remaining}
    else:
        state['build_progress'] = {'stage': stage, 'done': done, 'total': done}


def _refresh_genre_families(state, axes, candidates=()) -> bool:
    """Detach one current family interpretation for picking and persisted accounting."""
    rows = [*(state.get('pool') or []), *(state.get('picked') or []), *candidates]
    contexts = list((state.get('artist_contexts') or {}).values())
    genres = [*state.get('inputs', {}).get('genres', []),
              *state.get('inputs', {}).get('broad_genres', []),
              *(row.get('genre') for row in [*rows, *contexts])]
    previous = state.get('genre_families') or {}
    updated = {genre: axis[0] for genre, axis in axes.items()}
    changed = any(previous.get(genre) != family for genre, family in updated.items())
    state['genre_families'] = {**previous, **updated} if not candidates else updated
    for row in [*rows, *contexts]:
        row['family'] = axes.get(row.get('genre'), ('', ''))[0]
    return changed


def _repair_artist_clusters(state):
    """Apply neighborhood repair to draft controls and queued work, without acquisition."""
    neighborhoods = _neighborhoods(state)
    contexts = neighborhoods.contexts
    artists = neighborhoods.artists
    if not any(n in contexts for n in artists) or any(n not in contexts or not contexts[n]["genre"] for n in artists):
        return False
    explicit = {canonical_genre(g) for g in neighborhoods.genres}
    broad_explicit = {canonical_genre(g) for g in neighborhoods.broad_genres}
    repair = neighborhoods.repair(state["pool"])
    state["pool"] = repair.pool
    changed = repair.changed
    live = {"genre:" + _axis_genre(c) for c in repair.pool if c["source"] == "theirs"}
    axes = state.get("axes", {}).get("theirs", [])
    genres = {a["key"]: a["name"] for a in axes if a["kind"] == "genre"}
    genres.update({k: k.split(":", 1)[1].removeprefix("broad:") for k in state.get("targets", {}).get("theirs", {})
                   if k.startswith("genre:")})
    obsolete = {key for key, genre in genres.items() if key not in live
                and (canonical_genre(genre) not in broad_explicit if key.startswith("genre:broad:")
                     else (not neighborhoods.for_genre(genre) and canonical_genre(genre) not in explicit))}
    if obsolete:
        state["axes"]["theirs"] = [a for a in axes if a["key"] not in obsolete]
        for key in obsolete:
            state.get("targets", {}).get("theirs", {}).pop(key, None)
        state["pending"] = [p for p in state.get("pending", []) if p.get("want") not in obsolete]
        changed = True
    if changed:
        state["done_widening"] = []  # the previous search may have fetched the wrong neighborhood
        kept_broad = {"broad:" + g for g in broad_explicit}
        state["done_inputs"] = [n for n in state.get("done_inputs", [])
                                if n not in repair.removed_inputs or n in artists
                                or canonical_genre(n) in explicit or n in kept_broad]
    return changed


# --------------------------------------------------------------------------- picking

def _pool_targets(recipe):
    """(own_pool_size, other_pool_size) for a recipe's target length. Both sides are drawn deeper
    than their current share needs, so moving the mix slider after the build still has candidates to
    reach for without a rebuild. Their side is capped harder: every candidate costs a Deezer lookup,
    and the build has to stay interactive."""
    slots = max(8, math.ceil(recipe["target_minutes"] * 60 / AVG_TRACK_S))
    return (min(140, max(16, int(slots * POOL_SLACK))),
            min(MAX_OTHER_POOL, max(12, int(slots * POOL_SLACK * 0.6))))


def _picked_row(candidate):
    row = {key: candidate[key] for key in ROW_FIELDS}
    for key in ('passenger_similarity', 'artist_ids', 'artist_browse_id', 'input', 'local_id', 'key', 'broad_genre'):
        if key in candidate:
            row[key] = candidate[key]
    return row


def repick_values(state: DraftState, inputs: DraftInputs) -> DraftState:
    """Re-draw the whole playlist under the state's current mix, familiarity, genre/era quotas and
    crossed-out slots. Mutates and returns `state` (picked, stats, axes).

    Their side comes from the draft's cached pool - it cost network time to assemble. Your side is
    read fresh from the library for each transition. A draft start can pass its freshly detached
    pool rather than reading it twice. The full collection remains eligible, without network I/O."""
    own = inputs.own
    if inputs.version_policy is not None:
        state['version_policy'] = deepcopy(inputs.version_snapshot or inputs.version_policy)
    _refresh_genre_families(state, inputs.genre_axes, own)
    _repair_artist_clusters(state)
    for party in ("mine", "theirs"):
        state["axes"][party] = road_trip_axes.normalize(state["axes"][party], state["targets"][party])
    pool = own + [c for c in state["pool"] if c["source"] != "mine"]
    result = road_trip_mix.construct(road_trip_mix.MixRequest(
        candidates=pool, own_pct=state["own_pct"], familiarity_pct=state["familiarity_pct"],
        target_minutes=state["target_minutes"], seed=state["seed"],
        artists=state.get("inputs", {}).get("artists", []), genres=state.get("inputs", {}).get("genres", []),
        broad_genres=state.get("inputs", {}).get("broad_genres", []),
        targets=state.get("targets") or {}, banned=[*state["banned"], *sorted(inputs.excluded)],
        previous=state.get("prev") or [],
        building=bool(state.get("building")), genre_families=state['genre_families'],
        ranking=inputs.ranking, artist_refs=state.get('inputs', {}).get('artist_refs', {}),
        version_policy=inputs.version_policy, version_keys=inputs.version_keys),
        random.Random(state["seed"]))
    groups, picked, short = result.groups, result.picked, result.short
    state["blend_available"] = result.blend_available
    mine, theirs = picked["yours"] + picked["blend"], picked["theirs"]
    ordered = result.ordered
    # The chosen rows are stored in full, not as ids into a pool: your side isn't kept anywhere, and
    # rendering the playlist (or saving it to YouTube) shouldn't have to reconstruct it.
    state["picked"] = [_picked_row(c) for c in ordered]
    state["picks"] = [source_id(c) for c in ordered]
    state["stats"] = {"short": short, "version_short": result.version_short}
    restat(state)
    seeds_inputs = state.get("inputs") or {}
    state["axes"] = {"mine": road_trip_axes.merge(state.get("axes", {}).get("mine"), mine,
                                         groups["yours"] + groups["blend"]),
                     "theirs": road_trip_axes.merge(state.get("axes", {}).get("theirs"), theirs,
                                           groups["theirs"],
                                           artists=seeds_inputs.get("artists", []),
                                           artist_refs=seeds_inputs.get("artist_refs", {}))}
    for party, axes in state["axes"].items():        # carry each slider's pinned request, if any
        targets = (state.get("targets") or {}).get(party, {})
        for a in axes:
            a["target"] = targets.get(a["key"])
            if party == "theirs" and a["kind"] == "genre":
                a["artists"] = [] if a.get("broad") else list(_neighborhoods(state).for_genre(a["name"]))
    # Untagged tracks can't sit on any slider; the panel says so rather than showing an empty column.
    state["untagged"] = {"mine": sum(1 for c in mine if not _axis_genre(c)),
                         "theirs": sum(1 for c in theirs if not _axis_genre(c))}
    for party in ("mine", "theirs"):
        state["axes"][party] = road_trip_axes.normalize(state["axes"][party], state["targets"][party])
    return state


def reroll_values(state: DraftState, index, inputs: DraftInputs) -> DraftState:
    """Cross out one slot: ban that track for this draft and fill the hole, leaving every other slot
    exactly where it is. Repeated crossings keep giving different replacements (the rng is seeded by
    how many have been crossed out so far)."""
    rows = state["picked"]
    if not (0 <= index < len(rows)):
        return state
    gone = rows[index]
    state["banned"] = sorted(set(state["banned"]) | {source_id(gone)})
    if (inputs.version_policy is not None and freshness_key(state.get('version_policy'))
            != freshness_key(inputs.version_policy)):
        return repick_values(state, inputs)
    banned = set(state["banned"]) | inputs.excluded
    used = {source_id(r) for r in rows}
    # Replace like with like, so crossing out a track doesn't quietly shift the mine/theirs balance.
    side = "mine" if gone.get("source") == "mine" else "theirs"
    known = {**{source_id(row): row['key'] for row in rows if row.get('key')}, **inputs.version_keys}
    pool = road_trip_mix.unique_candidates(
        inputs.own + [c for c in state['pool'] if c['source'] != 'mine'], known, banned | used)
    pool = [c for c in pool if ('mine' if c['source'] == 'mine' else 'theirs') == side]
    if _refresh_genre_families(state, inputs.genre_axes, pool):
        eligible = [inputs.ranking.annotate(candidate) for candidate in inputs.own]
        if side != 'mine':
            _refresh_genre_families(state, inputs.genre_axes, eligible)
        state['blend_available'] = any(source_id(c) not in banned and _mix_source(c,state)=='blend'
                                       for c in eligible)
    # ...and, where a slider is pinned, from the same genre/decade, so one swap can't breach a quota.
    theirs_inputs = state.get("inputs", {})
    theirs_artists = theirs_inputs.get("artists", []) if side == "theirs" else ()
    theirs_refs = theirs_inputs.get("artist_refs", {}) if side == "theirs" else {}
    quotas = _quota_weights(state, side, available=[c for c in state["pool"] if c["source"] != "mine"]
                            if side == "theirs" else None)
    eligible = (inputs.ranking.annotate(c) for c in pool
                if source_id(c) not in used and source_id(c) not in banned)
    cands = [c for c in eligible if _mix_source(c, state) == _mix_source(gone, state)
             and all(_bucket(c, kind, q, theirs_artists, theirs_refs) == _bucket(gone, kind, q, theirs_artists, theirs_refs)
                     for kind, q in quotas.items())]
    rng = random.Random(state["seed"] + len(state["banned"]))
    fam = state["familiarity_pct"] / 100.0
    penalized = set(state.get("prev") or [])
    def key_for(row):
        return inputs.version_keys.get(source_id(row), row.get('key'))

    versions = VersionSelection(inputs.version_policy,
                                existing=(key_for(row) for pos, row in enumerate(rows) if pos != index))
    order = sample_order([c for c in cands if versions.permits(key_for(c))], rng, fam, penalized, inputs.ranking,
                         draw_key=(lambda row: versions.draw_key(key_for(row) or '@' + source_id(row)))
                         if versions.memberships else None, draws={})
    if side == "theirs":
        seeds = state.get("inputs", {})
        artists, refs = seeds.get("artists", []), seeds.get("artist_refs", {})
        was_named = bool(selected_artist(gone, artists, refs))
        same_group = [c for c in order if bool(selected_artist(c, artists, refs)) == was_named]
        order = same_group or order
    if order:
        rows[index] = _picked_row(order[0])
    else:
        rows.pop(index)                       # nothing left to offer: the slot just goes away
    state["picks"] = [source_id(r) for r in rows]
    restat(state)
    return state


# --------------------------------------------------------------------------- build / view

def _resolved_initial_targets(seeds, initial_targets):
    if not initial_targets:
        return {}, {}
    artists = seeds.get("artists") or ()
    refs = seeds.get("artist_refs") or {}
    genres = {canonical_genre(g) for g in seeds.get("genres") or () if g}
    broad = {canonical_genre(g) for g in seeds.get("broad_genres") or () if g}
    theirs, mine = {}, {}
    for axis, raw in initial_targets.items():
        try:
            val = max(0.0, min(1.0, float(raw)))
        except (TypeError, ValueError):
            continue
        if axis.startswith("artist:"):
            raw_artist = axis.split(":", 1)[1]
            resolved = raw_artist if raw_artist in artists else None
            if resolved is None and (parsed := parse_youtube_artist_choice(raw_artist)):
                ybrowse, yname = parsed
                for a in artists:
                    ref = refs.get(a) or {}
                    if (ref.get("browse_id") and ref.get("browse_id") == ybrowse) or (
                            (ref.get("name") or a).strip().casefold() == yname.strip().casefold()):
                        resolved = a
                        break
            if resolved is not None:
                theirs["artist:" + resolved] = val
        elif axis.startswith("genre:broad:"):
            if (name := canonical_genre(axis.removeprefix("genre:broad:"))) in broad:
                theirs["genre:broad:" + name] = val
        elif axis.startswith("genre:"):
            if (name := canonical_genre(axis.removeprefix("genre:"))) in genres:
                theirs["genre:" + name] = val
        elif axis.startswith("mine:genre:"):
            if name := canonical_genre(axis.removeprefix("mine:genre:")):
                mine["genre:" + name] = val
    return theirs, mine


def start_values(recipe, seed, inputs: DraftInputs, previous=None, *, initial_targets=None) -> DraftState:
    """Open a draft with YOUR half already picked. Reads only the library, so it returns in
    milliseconds and the playlist is on screen the instant the button is pressed; their half is
    filled in afterwards, chunk by chunk, by add_other_input. `previous` is the video_id list of the
    last build, penalized here so running the same recipe again gives a different playlist."""
    _, other_size = _pool_targets(recipe)
    seeds = recipe_inputs(recipe)
    pending = _pending_inputs(seeds)
    # Reuse this transition's detached library pool for readiness and its first pick.
    own = inputs.own
    bare = sum(1 for c in own if not (c["genre"] and c["year"]))
    state: DraftState = {"recipe_id": recipe["id"], "name": recipe["name"], "seed": seed,
             "own_pct": recipe["own_pct"],
             "blacklist_genres": list(recipe.get("blacklist_genres") or []),
             "familiarity_pct": recipe.get("familiarity_pct", 50),
             "target_minutes": recipe["target_minutes"], "pool": [], "picks": [],
             "picked": [], "banned": [], "own_facts": {},
             "targets": {"mine": {}, "theirs": {}}, "axes": {"mine": [], "theirs": []},
             "prev": list(previous or []), "stats": {}, "saved_playlist_id": None,
             # Two background phases follow: their tracks, then tagging yours. Either alone is
             # enough to keep the panel polling.
             "building": bool(pending) or bare > 0,
             "phase": "theirs" if pending else "mine",
             "pending": pending, "done_inputs": [], "own_facts_left": bare, "own_facts_done": 0,
             "build_error": None,
             "other_limit": other_size, "other_cap": other_cap(recipe["artists"], recipe["genres"],
                                                               other_size),
             # What the recipe looked like when this draft was drawn, so a later edit can tell what
             # actually changed (apply_recipe) instead of rebuilding from scratch.
             "inputs": seeds}
    theirs_targets, mine_targets = _resolved_initial_targets(seeds, initial_targets)
    if theirs_targets:
        state["targets"]["theirs"].update(theirs_targets)
    if mine_targets:
        state["targets"]["mine"].update(mine_targets)
    result = repick_values(state, inputs)
    sync_build_progress(result, reset=True)
    return result


def apply_recipe_values(state: DraftState, recipe, capture) -> DraftState:
    """Re-point a live draft at an edited recipe, WITHOUT starting over. The form stays usable while
    a playlist is on screen, so edits have to land on the mix you're looking at:

      · an artist or genre you removed  -> their tracks leave the pool immediately
      · one you added                   -> queued, and streamed in by the background worker
      · length / mix / familiarity      -> a re-pick, no network

    Returns the state; `state["pending"]` says whether the caller needs to run the worker again."""
    was_building = bool(state.get("building"))
    seeds = recipe_inputs(recipe)
    dropped = ({"artist:" + a for a in seeds["artists"]}
               | {"genre:" + g for g in seeds["genres"]}
               | {"broad_genre:broad:" + canonical_genre(g) for g in seeds.get("broad_genres", []) if canonical_genre(g)})
    was = ({"artist:" + a for a in state.get("inputs", {}).get("artists", [])}
           | {"genre:" + g for g in state.get("inputs", {}).get("genres", [])}
           | {"broad_genre:broad:" + canonical_genre(g) for g in state.get("inputs", {}).get("broad_genres", []) if canonical_genre(g)})
    gone = {i.split(":", 1)[1] for i in was - dropped}
    removed_genres = ({canonical_genre(g) for g in state.get("inputs", {}).get("genres", [])}
                      - {canonical_genre(g) for g in recipe["genres"]})
    removed_broad = ({canonical_genre(g) for g in state.get("inputs", {}).get("broad_genres", [])}
                     - {canonical_genre(g) for g in recipe.get("broad_genres") or ()})
    if set(seeds["artists"]) != set(state.get("inputs", {}).get("artists", [])):
        artists = set(seeds["artists"])
        genres = set(recipe["genres"]) | set(state.get("inputs", {}).get("genres", []))
        contexts = state.get("artist_contexts", {})
        expired = {ref.get("browse_id") or ref["name"] if isinstance(ref, dict) else ref
                   for artist, context in contexts.items() if artist not in artists
                   for ref in context.get("related", ())}
        state["artist_contexts"] = {a: c for a, c in contexts.items() if a in artists}
        # Genre pools depend on the seed artists too. Rebuild those neighborhoods after a seed
        # edit, and remove related tracks whose originating artist is no longer selected.
        state["pool"] = [c for c in state["pool"] if c.get("input") not in genres
                         and (not c.get("anchors") or artists.intersection(c["anchors"]))]
        represented = {c.get("artist_browse_id") or c.get("input") for c in state["pool"]}
        state["done_inputs"] = [n for n in state["done_inputs"]
                                if n not in genres and (n not in expired or n in represented or n in artists)]
        state["done_widening"] = []
        state["pending"] = [p for p in state["pending"] if p["name"] not in genres
                            and (not p.get("anchor") or p["anchor"] in artists)]
    if gone:      # their tracks came in per input, so they can leave the same way
        keep = {c["video_id"] for c in state["pool"]
                if c["source"] != "mine" and c.get("input") not in gone
                and c.get("genre_input") not in gone}
        state["pool"] = [c for c in state["pool"]
                         if c["source"] == "mine" or c["video_id"] in keep]
        state["done_inputs"] = [n for n in state["done_inputs"] if n not in gone]
        state["pending"] = [p for p in state["pending"] if input_key(p) not in gone]
    queued = set(state["done_inputs"]) | {input_key(p) for p in state["pending"]}
    new_explicit = [item for item in _pending_inputs(seeds) if input_key(item) not in queued]
    if new_explicit:
        explicit_pending = [p for p in state["pending"] if not p.get("related") and not p.get("widen_key")]
        other_pending = [p for p in state["pending"] if p.get("related") or p.get("widen_key")]
        state["pending"] = explicit_pending + new_explicit + other_pending
    state["name"] = recipe["name"]
    state["target_minutes"] = recipe["target_minutes"]
    state["own_pct"] = recipe["own_pct"]
    state["blacklist_genres"] = list(recipe.get("blacklist_genres") or [])
    state["familiarity_pct"] = recipe.get("familiarity_pct", state["familiarity_pct"])
    _, other_size = _pool_targets(recipe)
    state["other_cap"] = other_cap(recipe["artists"], [*recipe["genres"], *(recipe.get("broad_genres") or ())], other_size)
    # A full existing pool must still leave room for the newly selected inputs.
    state["other_limit"] = max(other_size, sum(c["source"] == "theirs" for c in state["pool"])
                               + len(state["pending"]) * state["other_cap"])
    state["inputs"] = seeds
    for genre in removed_genres:
        axis = "genre:" + genre
        if not _neighborhoods(state).for_genre(genre) and not road_trip_axes.available_seconds(state["pool"], axis):
            state["targets"]["theirs"].pop(axis, None)
            state["axes"]["theirs"] = [a for a in state["axes"]["theirs"] if a["key"] != axis]
    for genre in removed_broad:
        axis = "genre:broad:" + genre
        state["targets"]["theirs"].pop(axis, None)
        state["axes"]["theirs"] = [a for a in state["axes"]["theirs"] if a["key"] != axis]
    _repair_artist_clusters(state)
    road_trip_axes.sync_artists(
        state["axes"]["theirs"], state["targets"]["theirs"],
        [c for c in state.get("picked", []) if c["source"] != "mine"],
        seeds.get("artists", []), seeds.get("artist_refs", {}))
    for party in ("mine", "theirs"):
        state["axes"][party] = road_trip_axes.normalize(state["axes"][party], state["targets"][party])
    road_trip_axes.add_genres(state["axes"]["theirs"], state["targets"]["theirs"],
                              recipe["genres"], broad_genres=recipe.get("broad_genres") or ())
    if state["pending"]:
        state["building"] = True
        state["phase"] = "theirs"
    result = repick_values(state, capture(state))
    if result["pending"]:
        sync_build_progress(result, reset=not was_building)
    return result


def finish_values(state: DraftState, inputs: DraftInputs) -> DraftState:
    """Both background phases are done: the draft stops being provisional. The final re-pick is the
    first one allowed to cover a short side from the other, now that "short" is really true."""
    state["building"] = False
    state["phase"] = None
    state["pending"] = []
    state["build_progress"] = None
    return repick_values(state, inputs)


def normalized_values(state: DraftState, inputs: DraftInputs | None = None) -> DraftState:
    """Refresh current genre families, artist neighborhoods, eligibility and balances."""
    if inputs is not None and _refresh_genre_families(state, inputs.genre_axes):
        # A family edit changes availability too. Refresh the local eligibility
        # pool only when meanings change, while retaining every selected slot.
        banned = set(state['banned'])
        own = inputs.own or []
        _refresh_genre_families(state, inputs.genre_axes, own)
        state['blend_available'] = any(source_id(c) not in banned
                                       and _mix_source(inputs.ranking.annotate(c), state) == 'blend'
                                       for c in own)
    repaired = _repair_artist_clusters(state)
    if inputs is not None and repaired and not state["saved_playlist_id"]:
        return repick_values(state, inputs)
    if repaired:
        # Without a library handle, keep the existing order and repair its passenger rows too.
        pool = {c["video_id"]: c for c in state["pool"]}
        state["picked"] = [({**c, "cluster_genre": pool[c["video_id"]]["cluster_genre"]}
                            if c["source"] == "theirs" else c)
                           for c in state.get("picked", [])
                           if c["source"] != "theirs" or c["video_id"] in pool]
        state["picks"] = [source_id(c) for c in state["picked"]]
        restat(state)
        state["axes"]["theirs"] = road_trip_axes.merge(state["axes"]["theirs"],
                                             [c for c in state["picked"] if c["source"] == "theirs"],
                                             state["pool"])
    if inputs is not None and inputs.excluded:
        state['picked'] = [row for row in state.get('picked', []) if source_id(row) not in inputs.excluded]
        state['picks'] = [source_id(row) for row in state['picked']]
    for axis in state["axes"]["theirs"]:
        if axis["kind"] == "genre":
            axis["artists"] = [] if axis.get("broad") else list(_neighborhoods(state).for_genre(axis["name"]))
    theirs_inputs = state.get("inputs") or {}
    road_trip_axes.sync_artists(
        state["axes"]["theirs"], state["targets"]["theirs"],
        [c for c in state.get("picked", []) if c["source"] != "mine"],
        theirs_inputs.get("artists", []), theirs_inputs.get("artist_refs", {}))
    restat(state)
    for party in ("mine", "theirs"):
        state["axes"][party] = road_trip_axes.normalize(state["axes"][party], state["targets"][party])
    return state


def normalization_requires_pool(state, axes):
    """Whether repairing this snapshot needs current library eligibility."""
    state = deepcopy(state)
    changed = _refresh_genre_families(state, axes)
    repaired = _repair_artist_clusters(state)
    return changed or repaired


def set_share_values(state: DraftState, party, axis, share, inputs: DraftInputs) -> DraftState:
    """Set a requested share and proportionally rebalance the other genres or years on that side.

    Your side needs no widening: it IS your whole collection, so whatever rock you own is already in
    play. Theirs is finite and bought over the network, so a request bigger than their pool queues a
    YouTube search, run in the background by the caller (state["pending"]), classified on arrival and
    filtered to the axis so a loose search can't pollute the mix."""
    if party not in ("mine", "theirs") or not axis.startswith(("genre:", "era:", "artist:")):
        return state
    if axis.startswith("artist:") and party != "theirs":
        return state
    was_building = bool(state.get("building"))
    share = max(0.0, min(1.0, float(share)))
    road_trip_axes.rebalance(state["axes"].setdefault(party, []),
                             state["targets"].setdefault(party, {}), axis, share)
    if party == "theirs" and axis.startswith("artist:") and share > 0:
        akey = axis.split(":", 1)[1]
        refs = (state.get("inputs") or {}).get("artist_refs") or {}
        if not any(c.get("source") != "mine" and selected_artist(c, [akey], refs) for c in state["pool"]):
            widen_key = f"artist:{akey}"
            queued = set(state.get("done_widening", [])) | {p.get("widen_key") for p in state["pending"]}
            if widen_key not in queued and (item := artist_item(akey, refs)):
                item["widen_key"] = widen_key
                state["other_limit"] += state["other_cap"]
                state["pending"].append(item)
                state["building"] = True
                state["phase"] = "theirs"
    if party == "theirs" and not axis.startswith("artist:"):
        budget = state["target_minutes"] * 60 * (100 - state["own_pct"]) / 100.0
        prefix = axis.split(":", 1)[0] + ":"
        for key, target in state["targets"][party].items():
            if not key.startswith(prefix) or target <= 0:
                continue
            needs_context = (key.startswith("genre:") and not key.startswith("genre:broad:")
                             and state["inputs"].get("artists")
                             and any(not c.get("cluster_genre") for c in state["pool"]
                                     if road_trip_axes.matches(c, key)))
            if not needs_context and road_trip_axes.available_seconds(state["pool"], key) >= target * budget:
                continue
            queued = set(state.get("done_widening", [])) | {p.get("widen_key") for p in state["pending"]}
            fresh = []
            for term in road_trip_axes.widen_terms(state["pool"], state.get("inputs", {}).get("genres", []), key,
                                                  family_genres=inputs.family_genres):
                widen_key = f"{key}:{target}:{budget}:{term}"
                if widen_key not in queued:
                    item = {"kind": "genre", "name": term, "want": key,
                            "related": True, "widen_key": widen_key}
                    if key.startswith("genre:broad:"):
                        item["broad"] = True
                    fresh.append(item)
            # Room for what the search brings back, or it arrives and is trimmed straight off.
            state["other_limit"] += len(fresh) * state["other_cap"]
            state["pending"] += fresh
            if state["pending"]:
                state["building"] = True
                state["phase"] = "theirs"
    result = repick_values(state, inputs)
    if result.get("building") and result.get("pending"):
        sync_build_progress(result, reset=not was_building)
    return result


def clear_share_values(state: DraftState, party, axis, inputs: DraftInputs) -> DraftState:
    """Release a balanced group so its genres or years follow the available tracks again."""
    targets = (state.get("targets") or {}).get(party, {})
    prefix = axis.split(":", 1)[0] + ":"
    for key in list(targets):
        if key.startswith(prefix):
            del targets[key]
    return repick_values(state, inputs)


