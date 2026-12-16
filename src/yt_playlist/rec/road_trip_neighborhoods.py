"""Resolve selected artists' genre and era neighborhoods through candidate acquisition.

This owner sees recipe inputs, artist contexts and passenger snapshots, never a complete draft or
job. Repairs return their consequences so the draft service can update its own axes and work queue.
"""
import math
import statistics
from collections import Counter
from dataclasses import dataclass, field
from itertools import zip_longest

from yt_playlist.rec import road_trip_axes as axes, road_trip_candidates as candidates
from yt_playlist.rec.road_trip_artists import artist_item, selected_artist
from yt_playlist.rec.road_trip_mix import _axis_genre
from yt_playlist.util import genre_map


@dataclass
class ClusterRepair:
    pool: list[dict]
    removed_inputs: set[str]
    changed: bool


@dataclass
class ClusterBatch:
    pool: list[dict]
    fresh: list[dict]


def _artist_reference(value):
    if isinstance(value, str):
        return value, None  # Earlier drafts retain names alone.
    return value['name'], value.get('browse_id')


@dataclass
class ArtistNeighborhoods:
    artists: list[str]
    genres: list[str]
    contexts: dict[str, dict]
    refs: dict[str, dict] = field(default_factory=dict)
    broad_genres: list[str] = field(default_factory=list)

    def remember(self, name, songs, related):
        songs = [c for c in songs if selected_artist(c, [name], self.refs)]
        genres = Counter(c["genre"] for c in songs if c["genre"])
        years = [c["year"] for c in songs[:5] if c.get("year")]
        genre = genres.most_common(1)[0][0] if genres else ''
        family = next((c['family'] for c in songs if c['genre']==genre and c.get('family')), '')
        self.contexts[name] = {"genre": genre, "family":family,
                               "year": round(statistics.median(years)) if years else None,
                               "related": list(related)}

    def for_genre(self, genre):
        """A seed anchors its own specific genre; a shared family would conflate distinct sliders."""
        genre = axes.canonical_genre(genre)
        return {name: context for name, context in self.contexts.items()
                if name in self.artists and genre and axes.canonical_genre(context["genre"]) == genre}

    def genre_input(self, pool, genre):
        genres = {axes.canonical_genre(g): g for g in self.genres}
        genre = axes.canonical_genre(genre)
        if genre in genres:
            return genres[genre]
        for candidate in pool:
            origin = axes.canonical_genre(candidate.get("genre_input") or candidate.get("input"))
            if _axis_genre(candidate) == genre and origin in genres:
                return genres[origin]
        return None

    def attribute_input(self, name, kind, fresh, existing, related, anchor=None):
        """Attach seed provenance or filter a related input to its seed's genre and era."""
        if kind == "artist" and name in self.artists:
            self.remember(name, fresh + existing, related)
            for candidate in fresh:
                candidate.update(cluster_genre=candidate["genre"], anchors=[name])
        elif anchor and (context := self.contexts.get(anchor)):
            family = context.get('family',genre_map.family(context["genre"]))
            fresh = [c for c in fresh if self.anchors(c, {anchor: context})
                     and (not c["genre"] or c["genre"] == context["genre"]
                          or (family and c["family"] == family))]
            for candidate in fresh:
                candidate.update(cluster_genre=context["genre"], anchors=[anchor])
        return fresh

    def anchors(self, candidate, contexts):
        """Seeds keep their whole catalogs; one-hop peers need dates within ten years of the seed."""
        artist, anchors = candidate["artist"].casefold(), []
        for name, context in contexts.items():
            if selected_artist(candidate, [name], self.refs):
                anchors.append(name)
            elif any(candidate.get('artist_browse_id') == browse if browse else artist == label.casefold()
                     for label, browse in map(_artist_reference, context['related'])):
                year, seed_year = candidate.get("year"), context.get("year")
                if seed_year is None or (year and abs(year - seed_year) <= 10):
                    anchors.append(name)
        return anchors

    def repair(self, pool):
        """Replace legacy family-wide assignments; defer pruning until all seed contexts exist."""
        contexts = {name: c for name, c in self.contexts.items() if name in self.artists}
        if not contexts or any(n not in contexts or not contexts[n]["genre"] for n in self.artists):
            return ClusterRepair(pool, set(), False)
        explicit = {axes.canonical_genre(g) for g in self.genres}
        broad_explicit = {axes.canonical_genre(g) for g in self.broad_genres}
        kept, removed, changed = [], set(), False
        for candidate in pool:
            if candidate.get("broad_genre"):
                broad = axes.canonical_genre(candidate["broad_genre"])
                if broad in broad_explicit:
                    kept.append(candidate)
                else:
                    removed.add("broad:" + broad)
                    changed = True
                continue
            origin = candidate.get("genre_input") or candidate.get("input")
            if candidate["source"] == "mine" or not origin:
                kept.append(candidate)
                continue
            direct = selected_artist(candidate, contexts, self.refs)
            if direct:
                anchors = [direct]
            else:
                anchors = [n for n in self.anchors(candidate, contexts)
                           if not contexts[n]["genre"] or not candidate["genre"]
                           or contexts[n].get('family', genre_map.family(contexts[n]["genre"])) == candidate["family"]]
            if anchors:
                matching = [n for n in anchors if n in self.for_genre(candidate.get("cluster_genre"))]
                if not matching:
                    matching = [n for n in anchors if n in self.for_genre(candidate["genre"])]
                genre = axes.canonical_genre(contexts[(matching or anchors)[0]]["genre"]) or candidate["genre"]
                anchors = [n for n in anchors if axes.canonical_genre(contexts[n]["genre"]) == genre]
                changed |= candidate.get("cluster_genre") != genre or candidate.get("anchors") != anchors
                candidate.update(cluster_genre=genre, anchors=anchors)
            elif axes.canonical_genre(origin) in explicit and not self.for_genre(_axis_genre(candidate)):
                changed |= bool(candidate.get("cluster_genre") or candidate.get("anchors"))
                candidate.update(cluster_genre="", anchors=[])
            else:
                removed.add(origin)
                changed = True
                continue
            kept.append(candidate)
        return ClusterRepair(kept, removed, changed)

    def ensure_contexts(self, context, project, feature_axes):
        """Hydrate old drafts only in the acquisition worker, using the original seed pages."""
        for name in self.artists:
            if name not in self.contexts:
                item = artist_item(name, self.refs)
                if item is None:
                    self.remember(name, [], [])
                else:
                    options = {'browse_id': item['browse_id']} if item.get('browse_id') else {}
                    batch = context(item['name'], **options)
                    self.remember(name, project(batch.rows), batch.related)
        genre_axes = feature_axes(self.contexts[name]['genre'] for name in self.artists)
        for name in self.artists:
            self.contexts[name]['family'] = genre_axes.get(self.contexts[name]['genre'], ('', None))[0]

    def resolve(self, pool, genre, cap, *, context, project, feature_axes, songs):
        """Return a bounded seed neighborhood; None allows an independent genre acquisition."""
        self.ensure_contexts(context, project, feature_axes)
        contexts = self.for_genre(genre)
        if not contexts:
            if (self.artists and all(self.contexts.get(n, {}).get("genre") for n in self.artists)
                    and not self.genre_input(pool, genre)):
                return ClusterBatch(pool, [])  # an obsolete derived slider cannot broaden discovery
            return None
        genre = axes.canonical_genre(genre)
        family = feature_axes([genre]).get(genre, ('', None))[0]
        kept = []
        for candidate in pool:
            if candidate["source"] == "theirs" and axes.matches(candidate, "genre:" + genre):
                anchors = self.anchors(candidate, contexts)
                if not anchors:
                    continue
                candidate.update(cluster_genre=genre, anchors=anchors)
            kept.append(candidate)
        known = {c["video_id"] for c in kept}
        neighborhoods = []
        for key, facts in contexts.items():
            item = artist_item(key, self.refs)
            seed = [(item['name'], item.get('browse_id'))] if item is not None else []
            neighborhoods.append([*seed, *map(_artist_reference, facts['related'])])
        names = list(dict.fromkeys(n for group in zip_longest(*neighborhoods) for n in group if n))
        per_artist = max(2, math.ceil(cap / max(1, len(names))))
        out = []
        for name, browse in names[:candidates.GENRE_ARTISTS]:
            if any(name == item['name'] and browse == item.get('browse_id') and key not in contexts
                   for key in self.artists if (item := artist_item(key, self.refs))):
                continue
            available = songs(name, browse_id=browse) if browse else songs(name)
            rows = [r for r in available if r["video_id"] not in known]
            accepted = 0
            for candidate in project(rows[:per_artist * 3]):
                anchors = self.anchors(candidate, contexts)
                compatible = (not candidate["genre"] or candidate["genre"] == genre
                              or (family and candidate["family"] == family))
                if not anchors or not compatible:
                    continue
                candidate.update(cluster_genre=genre, anchors=anchors, input=genre)
                out.append(candidate)
                known.add(candidate["video_id"])
                accepted += 1
                if len(out) >= cap:
                    return ClusterBatch(kept, out)
                if accepted >= per_artist:
                    break
        return ClusterBatch(kept, out)
