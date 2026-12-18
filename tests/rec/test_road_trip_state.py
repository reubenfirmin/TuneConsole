"""Persisted drafts can be normalized without acquiring candidates or starting a job."""
from copy import deepcopy

from yt_playlist.rec import road_trip_axes as axes
from yt_playlist.rec.road_trip_neighborhoods import ArtistNeighborhoods
from yt_playlist.util import genre_map


def track(video_id, artist="Seed", genre="Rock", year=1995, source="theirs", **extra):
    return {"video_id": video_id, "artist": artist, "title": video_id, "album": "", "thumbnail": None,
            "genre": genre, "family": genre_map.family(genre), "year": year, "decade": str(year // 10 * 10),
            "duration": 240, "source": source, **extra}


def test_neighborhood_repair_needs_only_recipe_context_and_pool():
    neighborhoods = ArtistNeighborhoods(["Seed"], ["Jazz"], {
        "Seed": {"genre": "Alternative Rock", "year": 1995, "related": ["Peer"]}})
    pool = [track("seed", genre="Alternative Rock", year=2025, input="Seed"),
            track("peer", artist="Peer", genre="Indie Rock", input="Alternative Rock"),
            track("revival", artist="Peer", genre="Indie Rock", year=2025, input="Alternative Rock"),
            track("jazz", artist="Guest", genre="Jazz", input="Jazz", family="jazz")]
    repaired = neighborhoods.repair(pool)
    assert repaired.changed
    assert [c["video_id"] for c in repaired.pool] == ["seed", "peer", "jazz"]
    assert [c["cluster_genre"] for c in repaired.pool] == ["Alternative Rock", "Alternative Rock", ""]
    assert repaired.removed_inputs == {"Alternative Rock"}
    assert list(neighborhoods.for_genre("alt rock")) == ["Seed"]
    assert not neighborhoods.for_genre("Indie Rock")


def test_balancing_does_not_require_or_mutate_a_draft_or_candidate_snapshot():
    pool = [track("rock"), track("jazz", genre="Jazz", family="jazz")]
    before = deepcopy(pool)
    rows = axes.merge([], pool, pool)
    targets = {"era:1990": 1.0}
    axes.rebalance(rows, targets, "genre:Rock", .25)
    rows = axes.normalize(rows, targets)
    assert targets == {"era:1990": 1.0, "genre:Rock": .25, "genre:Jazz": .75}
    assert [(a["key"], a["balance_pct"]) for a in rows] == [
        ("genre:Rock", 25), ("genre:Jazz", 75), ("era:1990", 100)]
    assert [a["share"] for a in rows] == [.5, .5, 1.0]
    assert axes.available_seconds(pool, "genre:Rock") == 240
    assert pool == before
