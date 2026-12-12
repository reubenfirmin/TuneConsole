"""The persisted JSON draft contract and its local normalization/view operations.

Transitions in road_trip mutate and return this same mapping. The web application owns persistence,
generation checks and job lifetime. No job handles, clients or library handles belong in this JSON.
Optional fields are populated lazily.
"""
from typing import NotRequired, TypedDict
from yt_playlist.util.version_policy import VersionPolicy

from yt_playlist.rec.road_trip_mix import (
    AVG_TRACK_S, _apportion_percentages, _mix_source, _mix_weights, _quota_weights, _quotas, missed_balances,
)

MAX_OTHER_POOL = 44
ROW_FIELDS = ("video_id", "title", "artist", "album", "thumbnail", "duration", "source",
              "genre", "family", "year", "decade", "cluster_genre")


class DraftSelections(TypedDict):
    artists: list[str]
    genres: list[str]
    artist_refs: NotRequired[dict[str, dict]]


class DraftState(TypedDict):
    recipe_id: int
    name: str
    seed: int
    own_pct: int
    familiarity_pct: int
    blacklist_genres: list[str]
    target_minutes: int
    inputs: DraftSelections
    pool: list[dict]
    picked: list[dict]
    picks: list[str]
    banned: list[str]
    prev: list[str]
    targets: dict[str, dict[str, float]]
    axes: dict[str, list[dict]]
    stats: dict
    building: bool
    phase: str | None
    pending: list[dict]
    done_inputs: list[str]
    own_facts: dict[str, dict]
    own_facts_left: int
    other_limit: int
    other_cap: int
    saved_playlist_id: str | None
    artist_contexts: NotRequired[dict[str, dict]]
    genre_families: NotRequired[dict[str, str]]
    own_facts_done: NotRequired[int]
    done_widening: NotRequired[list[str]]
    untagged: NotRequired[dict[str, int]]
    blend_available: NotRequired[bool]
    build_error: NotRequired[str | None]
    version_policy: NotRequired[VersionPolicy]
    song_source: NotRequired[str]


def draft_tracks(state: DraftState) -> list[dict]:
    """Full ordered rows ready for rendering or playlist_generated.create_generated_playlist."""
    return list(state.get("picked") or [])


def restat(state: DraftState) -> None:
    """Refresh counts and duration after a transition, preserving its insufficiency report."""
    picked = draft_tracks(state)
    for candidate in picked:
        candidate["mix_source"] = _mix_source(candidate, state)
    mine = [c for c in picked if c["source"] == "mine"]
    theirs = [c for c in picked if c["source"] != "mine"]
    yours = [c for c in picked if c["mix_source"] == "yours"]
    blend = [c for c in picked if c["mix_source"] == "blend"]
    state.setdefault("blend_available", bool(blend))

    def mins(rows):
        return round(sum((c["duration"] or AVG_TRACK_S) for c in rows) / 60)

    state["stats"] = {**state.get("stats", {}), "minutes": mins(picked),
                      "own_count": len(mine), "their_count": len(theirs),
                      "own_minutes": mins(mine), "their_minutes": mins(theirs),
                      "yours_count": len(yours), "blend_count": len(blend),
                      "yours_minutes": mins(yours), "blend_minutes": mins(blend),
                      "overlap_count": len(blend),
                      "balance_short": {party: missed_balances(rows, _quotas(_quota_weights(state, party), len(rows)))
                                        for party, rows in (("mine", mine), ("theirs", theirs))},
                      "mix_targets": _apportion_percentages(_mix_weights(state), len(picked))}
