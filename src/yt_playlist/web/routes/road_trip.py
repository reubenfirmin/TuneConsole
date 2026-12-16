"""Road Trip tab: saved recipes blending your taste-weighted tracks with popular tracks pulled from
YouTube for other people's artists/genres.

Building a recipe produces an on-screen draft: the expensive pool assembly
runs once (/build), and every control after it - the mine/theirs mix, the familiarity lean, the
per-party genre and era sliders, crossing a slot out - re-picks from the stored pool with no network
(rec/road_trip.py). Saving makes an ordinary app playlist through the shared
recording-playlist save path.

Editor endpoints re-render the whole page body (draft + recipe list) into #road-trip-body. The
two are coupled - saving a draft updates its recipe's "last generated" link, deleting a recipe drops
its draft - so one swap keeps them consistent. Saving uses the standard generated-playlist
result, which closes the loading screen and opens the saved playlist.
"""
import json

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response

from yt_playlist.core.activity import activity_for
from yt_playlist.core.road_trip_contract import (
    MIN_TARGET_MINUTES, MAX_TARGET_MINUTES, custom_genre_key, parse_youtube_artist_choice,
)
from yt_playlist.util.genre_catalog import normalize
from yt_playlist.web.context import Ctx, request_form
from yt_playlist.composition.road_trip_composition import drafts as compose_drafts


def _clean_list(raw):
    try:
        vals = json.loads(raw or "[]")
    except (ValueError, TypeError):
        return []
    return [v.strip() for v in vals if isinstance(v, str) and v.strip()]


def _dedupe_role_genres(labels, store):
    deduped, seen = [], set()
    repo = store.road_trip.repository
    for label in labels:
        candidates = repo.genre_candidates(label, normalize(label))
        if len(candidates) == 1:
            key = ('canonical', next(iter(candidates)))
        elif not candidates:
            key = ('custom', custom_genre_key(label))
        else:
            deduped.append(label)
            continue
        if key not in seen:
            seen.add(key)
            deduped.append(label)
    return deduped


def _pct(raw, default):
    try:
        return max(0, min(100, int(float(raw))))
    except (TypeError, ValueError):
        return default


def _clean_targets(raw):
    try:
        vals = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return None
    if not isinstance(vals, dict):
        return None
    out = {}
    for k, v in vals.items():
        if isinstance(k, str) and k.startswith(("artist:", "genre:", "mine:genre:")):
            try:
                out[k] = max(0.0, min(1.0, float(v)))
            except (TypeError, ValueError):
                continue
    return out or None


def _default_route_name(artists, genres, broad_genres, store):
    labels = []
    for raw in artists:
        if parsed := parse_youtube_artist_choice(raw):
            name = parsed[1]
        elif raw.startswith("@artist:"):
            row = store.artists.get_artist(raw)
            name = row["name"] if row else ""
        else:
            name = raw
        if name and name not in labels:
            labels.append(name)
    if not labels:
        for genre in (*genres, *broad_genres):
            if genre and genre not in labels:
                labels.append(genre)
    labels = labels[:3]
    if not labels:
        return "Road Trip"
    if len(labels) == 1:
        return labels[0]
    if len(labels) == 2:
        return f"{labels[0]} & {labels[1]}"
    return f"{labels[0]}, {labels[1]} & {labels[2]}"


def build(ctx) -> APIRouter:
    router = APIRouter()
    store, templates = ctx.store, ctx.templates
    work = activity_for(ctx)
    drafts = compose_drafts(store, now=ctx.now_fn, work=work, spawn=work.start_worker)
    commands = Ctx.road_trip_commands(ctx, drafts)

    def _body(request, recipe_id=None, error=None, blank=False):
        """The whole page body. `recipe_id` picks which recipe the editor is loaded with (and whose
        draft is shown); `blank` empties the editor for a new one."""
        return templates.TemplateResponse(request, "_partials/road_trip_body.html",
                                          commands.page(recipe_id, error=error, blank=blank))

    @router.get("/road_trip")
    def road_trip_page(request: Request):
        return templates.TemplateResponse(
            request, "road_trip.html", commands.page())

    @router.post("/road_trip/recipes/{recipe_id}/edit")
    def edit_recipe(request: Request, recipe_id: int):
        """Load a saved recipe into the editor (and show its draft, if it has one)."""
        return _body(request, recipe_id)

    @router.post("/road_trip/new")
    def new_road_trip(request: Request):
        """Clear the editor without mixing route creation into the live tuning controls."""
        return _body(request, blank=True)

    @router.post("/road_trip/recipes")
    def save_recipe(request: Request, form=Depends(request_form)):
        try:
            recipe_id = int(form.get("id")) if form.get("id") else None
        except (TypeError, ValueError):
            recipe_id = None
        own_pct = _pct(form.get("own_pct"), 50)
        familiarity_pct = _pct(form.get("familiarity_pct"), 50)
        try:
            target_minutes = max(MIN_TARGET_MINUTES,
                                 min(MAX_TARGET_MINUTES, int(form.get("target_minutes") or 60)))
        except (TypeError, ValueError):
            target_minutes = 60
        artists = _clean_list(form.get("artists"))
        genres = _dedupe_role_genres(_clean_list(form.get("genres")), store)
        broad_genres = _dedupe_role_genres(_clean_list(form.get("broad_genres")), store)
        blacklist_genres = _dedupe_role_genres(_clean_list(form.get("blacklist_genres")), store)
        name = (form.get("name") or "").strip() or _default_route_name(artists, genres, broad_genres, store)
        try:
            recipe_id = commands.save_recipe(recipe_id, name, own_pct, artists, genres, target_minutes,
                familiarity_pct=familiarity_pct, blacklist_genres=blacklist_genres,
                broad_genres=broad_genres)
        except ValueError as exc:
            return _body(request, recipe_id, error=str(exc))
        if form.get("build") == "1":
            result = commands.build(recipe_id, initial_targets=_clean_targets(form.get("initial_targets")))
            return _body(request, recipe_id, error=result.get("error"))
        return _body(request, recipe_id)

    @router.delete("/road_trip/recipes/{recipe_id}")
    def delete_recipe(request: Request, recipe_id: int):
        commands.delete(recipe_id, recipe=True)
        return _body(request)

    @router.post("/road_trip/recipes/{recipe_id}/build")
    def build_recipe(request: Request, recipe_id: int):
        """Start a build and return the page at once, with YOUR half of the playlist already in it.
        Their half needs a YouTube page and a Deezer lookup per track, so it arrives in the
        background, one input at a time; the draft panel polls /progress until it settles.

        Seeded randomly and told what the last build used, so running the same recipe again gives a
        different playlist."""
        result = commands.build(recipe_id)
        if result.get('missing'):
            return JSONResponse({"error": "recipe not found"}, status_code=404)
        return _body(request, recipe_id, error=result.get('error'))

    @router.get("/road_trip/draft/{recipe_id}/progress")
    def draft_progress(request: Request, recipe_id: int, rev: str = ''):
        """What the panel polls while a build is running. Returns 204 when unchanged."""
        if rev:
            progress_rev_fn = getattr(commands.drafts, 'progress_revision', None)
            if callable(progress_rev_fn) and progress_rev_fn(recipe_id) == rev:
                return Response(status_code=204)
        data = commands.page(recipe_id)
        draft = data.get('draft')
        if rev and draft and draft.get('recipe_id') == recipe_id:
            state = draft['state']
            stats = state.get('stats') or {}
            current_rev = (
                f"{int(bool(state.get('building')))}:{state.get('phase') or ''}:"
                f"{len(state.get('done_inputs') or ())}:{len(state.get('pending') or ())}:"
                f"{stats.get('own_count', 0)}:{stats.get('their_count', 0)}"
            )
            if rev == current_rev:
                return Response(status_code=204)
        return templates.TemplateResponse(request, "_partials/road_trip_body.html", data)

    def _rendered(request, recipe_id, state):
        """Most changes are pure re-picks. One isn't: dragging a slider past what the pool holds
        queues YouTube searches to deepen it (rec.set_share), which the background worker then runs -
        so if anything ends up pending, it's already kicked off and the panel polls, exactly as a
        build does."""
        if state is None:
            return _body(request, error="That playlist is gone - build it again.")
        return _body(request, recipe_id)

    @router.post("/road_trip/draft/{recipe_id}/tilt")
    def tilt_draft(request: Request, recipe_id: int, form=Depends(request_form)):
        """Set the requested percentage and proportionally rebalance the rest of its slider group.
        The controls retain these targets while the worker finds matching tracks."""
        party, axis = form.get("party") or "", form.get("axis") or ""
        try:
            share = float(form.get("share")) / 100.0
        except (TypeError, ValueError):
            return _body(request, recipe_id)
        return _rendered(request, recipe_id, commands.tilt(recipe_id, party, axis, share))

    @router.post("/road_trip/draft/{recipe_id}/unpin")
    def unpin_draft(request: Request, recipe_id: int, form=Depends(request_form)):
        """Reset this genre or year group to follow the available tracks again."""
        party, axis = form.get("party") or "", form.get("axis") or ""
        return _rendered(request, recipe_id, commands.unpin(recipe_id, party, axis))

    @router.post("/road_trip/draft/{recipe_id}/slot/{index}")
    def reroll_slot(request: Request, recipe_id: int, index: int):
        """Cross out one slot; the recipe fills it back in with something else of the same side."""
        return _rendered(request, recipe_id, commands.reroll(recipe_id, index))

    @router.post("/road_trip/draft/{recipe_id}/shuffle")
    def shuffle_draft(request: Request, recipe_id: int):
        """A different draw from the same pool: no network, new seed."""
        return _rendered(request, recipe_id, commands.shuffle(recipe_id))

    @router.delete("/road_trip/draft/{recipe_id}")
    def discard_draft(request: Request, recipe_id: int):
        commands.delete(recipe_id)
        return _body(request, recipe_id)

    @router.post("/road_trip/draft/{recipe_id}/save")
    async def save_draft(request: Request, recipe_id: int, form=Depends(request_form)):
        """Save the on-screen order locally; its YouTube projection follows the shared mirror worker."""
        intent = None if form.get('draft_revision') else commands.admit_save()
        opts = {key: form[key] for key in ('membership_revision', 'draft_revision') if key in form}
        result = await activity_for(ctx).to_thread(commands.save, recipe_id, intent, form.get('launch_id', ''), **opts)
        return templates.TemplateResponse(request, '_partials/generated_result.html', result)

    @router.get("/road_trip/artist_genre")
    def artist_genre(name: str = ""):
        """The genre an artist plays, for the form to pre-fill "their genres" when one is added.

        Adding an artist almost always means "and more like this", and their genre is the handle for
        that - it pulls the genre's other top artists into the pool. Offering it as a removable chip
        beats making the user name it themselves. One memoized Last.fm call; silently empty without
        an API key, in which case the form just adds the artist."""
        name = name.strip()
        return JSONResponse({"genre": (commands.artist_genre(name) or "") if name
                             else ""})

    @router.get("/road_trip/artist_genres")
    def artist_genres(name: list[str] = Query(default=[])):
        names = list(dict.fromkeys(item.strip() for item in name if item and item.strip()))
        return JSONResponse({"genres": {item: (commands.artist_genre(item) or "") for item in names}})

    @router.get("/road_trip/autocomplete/artists")
    def autocomplete_artists(q: str = ""):
        return JSONResponse({'results': commands.autocomplete(q.strip())})

    return router
