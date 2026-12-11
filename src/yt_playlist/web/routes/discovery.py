"""Discovery Pools: tracks, albums and artists with engagement and expiry dates."""
from typing import Literal
from collections import Counter
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from yt_playlist.web.context import Ctx
from yt_playlist.web.commands import journal_endpoint


def track_pool_summary(tracks):
    """Distributions of saved metadata, independent of provider processing timestamps."""
    total = len(tracks)
    genres, eras = Counter(), Counter()
    labels = {}
    missing_genre = missing_year = without_metadata = 0
    for track in tracks:
        genre = (track.get("genre") or "").strip()
        genres[genre.casefold()] += 1
        labels.setdefault(genre.casefold(), genre)
        year = str(track.get("year") or "").strip()
        decade = f"{int(year[:4]) // 10 * 10}s" if len(year) >= 4 and year[:4].isdigit() else ""
        eras[decade] += 1
        missing_genre += not genre
        missing_year += not decade
        without_metadata += not genre and not decade

    def bar(label, count, unknown=False):
        return {"label": label, "count": count, "pct": round(count / total * 100, 1) if total else 0,
                "unknown": unknown}

    ranked = sorted(((g, n) for g, n in genres.items() if g), key=lambda item: (-item[1], item[0]))
    genre_bars = [bar(labels[g], n) for g, n in ranked[:8]]
    if len(ranked) > 8:
        genre_bars.append(bar("Other genres", sum(n for _, n in ranked[8:])))
    if missing_genre:
        genre_bars.append(bar("No genre", missing_genre, True))
    era_bars = [bar(era, n) for era, n in sorted(eras.items()) if era]
    if missing_year:
        era_bars.append(bar("No year", missing_year, True))
    return {"genres": genre_bars, "eras": era_bars, "without_metadata": without_metadata,
            "gaps": [bar("No genre", missing_genre), bar("No year", missing_year)]}


class VisibleImpressions(BaseModel):
    kind: Literal["album", "artist", "track"]
    ids: list[str] = Field(default_factory=list, max_length=100)
    recording_ids: list[int] = Field(default_factory=list, max_length=100)
    view_id: UUID
    offer_id: str = Field(min_length=1, max_length=160)
    surface: Literal['home-discover', 'playlist', 'on-air-starter',
                     'on-air-stream'] | None = None


def build(ctx) -> APIRouter:
    router = APIRouter()
    templates = ctx.templates

    @router.get("/discovery")
    def discovery(request: Request):
        model = Ctx.discovery_actions(ctx).page(ctx.now_fn())
        return templates.TemplateResponse(request, "discovery.html",
            {**model, 'track_summary': track_pool_summary(model['tracks'])})

    @router.post("/discovery/impressions", status_code=204)
    @journal_endpoint
    def discovery_impressions(visible: VisibleImpressions):
        Ctx.discovery_actions(ctx).impressions(visible.kind, visible.ids, str(visible.view_id), ctx.now_fn(),
                                             recording_ids=visible.recording_ids if visible.kind == 'track' else (),
                                             surface=visible.surface, offer_id=visible.offer_id)
        return Response(status_code=204)

    return router
