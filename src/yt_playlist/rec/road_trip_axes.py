"""Road Trip axes and integer percentage budgets, independent of draft jobs and acquisition.

Functions accept only track snapshots, displayed axes and requested targets. They never read a
library or call a provider. Actual track shares remain separate from requested slider positions.
"""
from collections import Counter

from yt_playlist.providers import genres as genre_names
from yt_playlist.rec.road_trip_artists import selected_artist
from yt_playlist.rec.road_trip_mix import AVG_TRACK_S, DEFAULT_ARTIST_WEIGHT, _apportion_percentages, _axis_genre
from yt_playlist.util import genre_map

GENRE_BARS = 8


def _genre_axis_fields(raw_name):
    is_broad = raw_name.startswith("broad:")
    return raw_name.removeprefix("broad:"), is_broad


def canonical_genre(genre):
    genre = (genre or "").strip()
    # Retained axes keep their identity even when a provider genre is disabled.
    return (genre_names.match_tag(genre) or genre_names.canonical_name(genre.title())) if genre else ""


def matches(candidate, axis):
    kind, name = axis.split(":", 1)
    return _axis_genre(candidate) == name if kind == "genre" else candidate["decade"] == name


def available_seconds(pool, axis):
    """Passenger pool capacity; the live library is never a bounded passenger pool."""
    return sum((c["duration"] or AVG_TRACK_S) for c in pool
               if c["source"] != "mine" and matches(c, axis))


def widen_terms(pool, genres, axis, *, family_genres=None):
    """Search terms for a genre, or an era crossed with the genres already in play."""
    kind, name = axis.split(":", 1)
    if kind == "genre":
        name, _ = _genre_axis_fields(name)
        return list(family_genres.get(name,()) if family_genres is not None else genre_map.subgenres_of(name))[:3] or [name]
    names = list(genres) + [_axis_genre(c) for c in pool if c["source"] == "theirs"]
    seen, terms = set(), []
    for raw_genre in names:
        genre, _ = _genre_axis_fields(raw_genre)
        if genre and genre not in seen:
            seen.add(genre)
            terms.append(f"{genre} {name}s")
    return terms[:3] or [f"{name}s music"]


def order(axes):
    """Keep artist sliders first, genre sliders next, then decades on a number line."""
    return ([a for a in axes if a.get("kind") == "artist"]
            + [a for a in axes if a.get("kind") not in ("artist", "era")]
            + sorted((a for a in axes if a.get("kind") == "era"), key=lambda a: a.get("name") or ""))


def merge(previous, picked, available=(), max_genres=GENRE_BARS, *, artists=(), artist_refs=None):
    """Refresh observed shares, retaining pinned or still available sliders at zero.

    Only newly encountered genres count against the display limit. Existing controls retain their
    position while the pool can fill them; pinned controls survive even an exhausted pool.
    """
    total = len(picked) or 1
    counts = Counter(_axis_genre(c) for c in picked if _axis_genre(c))
    eras = Counter(c["decade"] for c in picked if c["decade"])
    shares = {("genre:" + name): count / total for name, count in counts.items()}
    shares.update({("era:" + name): count / total for name, count in eras.items()})
    live = {"genre:" + _axis_genre(c) for c in available if _axis_genre(c)}
    live |= {"era:" + c["decade"] for c in available if c["decade"]}
    out, seen = [], set()
    for axis in previous or []:
        if axis.get("kind") == "artist":
            continue
        if axis["key"] not in live and axis.get("target") is None:
            continue
        seen.add(axis["key"])
        out.append({**axis, "share": round(shares.get(axis["key"], 0.0), 3)})
    room = max(0, max_genres - sum(a["kind"] == "genre" for a in out))
    genres = sorted(((key, share) for key, share in shares.items()
                     if key not in seen and key.startswith("genre:")), key=lambda item: -item[1])[:room]
    eras = sorted((key, share) for key, share in shares.items()
                  if key not in seen and key.startswith("era:"))
    for key, share in genres + eras:
        kind, name = key.split(":", 1)
        display_name, is_broad = _genre_axis_fields(name) if kind == "genre" else (name, False)
        row = {"key": key, "kind": kind, "name": display_name, "share": round(share, 3)}
        if is_broad:
            row["broad"] = True
        out.append(row)
    if artists:
        refs = artist_refs or {}
        artist_list = list(dict.fromkeys(a for a in artists if a))
        artist_counts = Counter(a for c in picked if (a := selected_artist(c, artist_list, refs)))
        artist_total = sum(artist_counts.values())
        prev_artists = {a["key"]: a for a in (previous or []) if a.get("kind") == "artist"}
        ordered_artists = []
        for axis in previous or []:
            if axis.get("kind") == "artist":
                akey = axis.get("artist_key") or axis["key"].split(":", 1)[1]
                if akey in artist_list and akey not in ordered_artists:
                    ordered_artists.append(akey)
        for akey in artist_list:
            if akey not in ordered_artists:
                ordered_artists.append(akey)
        for akey in ordered_artists:
            key = "artist:" + akey
            prev = prev_artists.get(key)
            row = {
                "key": key,
                "kind": "artist",
                "name": (refs.get(akey) or {}).get("name") or akey,
                "artist_key": akey,
                "share": round(artist_counts[akey] / artist_total, 3) if artist_total else round(1 / len(ordered_artists), 3),
            }
            if prev and "target" in prev:
                row["target"] = prev["target"]
            out.append(row)
    return order(out)


def sync_artists(axes, targets, picked, artists, artist_refs=None):
    """Ensure every selected passenger artist has an artist slider and drop removed artists."""
    refs = artist_refs or {}
    wanted = list(dict.fromkeys(a for a in (artists or ()) if a))
    wanted_keys = {"artist:" + a for a in wanted}
    axes[:] = [a for a in axes if a.get("kind") != "artist" or a["key"] in wanted_keys]
    for key in [k for k in targets if k.startswith("artist:") and k not in wanted_keys]:
        del targets[key]
    if not wanted:
        axes[:] = order(axes)
        return
    for axis in axes:
        if axis.get("kind") == "artist":
            akey = axis.get("artist_key") or axis["key"].split(":", 1)[1]
            axis["artist_key"] = akey
            axis["name"] = (refs.get(akey) or {}).get("name") or axis.get("name") or akey
    axes[:] = normalize(axes, targets)
    existing = {a["key"]: a["balance_pct"] for a in axes if a["kind"] == "artist"}
    added = [a for a in wanted if ("artist:" + a) not in existing]
    if not added:
        return
    counts = Counter(a for c in (picked or ()) if (a := selected_artist(c, wanted, refs)))
    total = sum(counts.values())
    axes.extend({
        "key": "artist:" + akey,
        "kind": "artist",
        "name": (refs.get(akey) or {}).get("name") or akey,
        "artist_key": akey,
        "share": round(counts[akey] / total, 3) if total else round(1 / len(wanted), 3),
    } for akey in added)
    axes[:] = normalize(axes, targets)


def normalize(axes, targets):
    """Normalize one party's axes and targets in place; return its ordered axes.

    Artist rows are independent 0-100% intensity weights defaulting to 50%.
    Genre and era groups have independent 100%-sum budgets where unpinned rows take the remainder.
    """
    for kind in ("artist", "genre", "era"):
        rows = [a for a in axes if a["kind"] == kind]
        keys = {a["key"] for a in rows}
        for key in targets:
            if key.startswith(kind + ":") and key not in keys:
                name = key.split(":", 1)[1]
                display_name, is_broad = _genre_axis_fields(name) if kind == "genre" else (name, False)
                row = {"key": key, "kind": kind, "name": display_name, "share": 0.0}
                if kind == "artist":
                    row["artist_key"] = name
                elif is_broad:
                    row["broad"] = True
                axes.append(row)
                rows.append(row)
        if not rows:
            continue
        if kind == "artist":
            for row in rows:
                target = targets.get(row["key"])
                if target is not None:
                    pct = max(0, min(100, round(target * 100)))
                    targets[row["key"]] = pct / 100
                    row["target"] = targets[row["key"]]
                    row["balance_pct"] = pct
                else:
                    row["target"] = None
                    row["balance_pct"] = round(DEFAULT_ARTIST_WEIGHT * 100)
            continue
        pins = {a["key"]: targets[a["key"]] for a in rows if a["key"] in targets}
        floating = {a["key"]: a.get("share", 0.0) for a in rows if a["key"] not in pins}
        if pins:
            if len(rows) == 1:
                amounts = {rows[0]["key"]: round(next(iter(pins.values())) * 100)}
            elif sum(pins.values()) >= 1 or not floating:
                amounts = {key: 0 for key in floating}
                amounts.update(_apportion_percentages(pins))
            else:
                claimed = round(sum(pins.values()) * 100)
                amounts = _apportion_percentages(pins, claimed)
                amounts.update(_apportion_percentages(floating, 100 - claimed))
            targets.update({key: amounts[key] / 100 for key in pins})
        else:
            amounts = _apportion_percentages(floating)
        for row in rows:
            row["balance_pct"] = amounts[row["key"]]
            row["target"] = targets.get(row["key"])
    return order(axes)


def add_genres(axes, targets, genres, broad_genres=()):
    """Reserve equal shares for additions, scaling existing passenger genre shares together."""
    axes[:] = normalize(axes, targets)
    existing = {a["key"]: a["balance_pct"] for a in axes if a["kind"] == "genre"}
    added = {}
    for genre in genres:
        if (name := canonical_genre(genre)) and "genre:" + name not in existing:
            added["genre:" + name] = (name, False)
    for genre in broad_genres:
        if (name := canonical_genre(genre)) and "genre:broad:" + name not in existing:
            added["genre:broad:" + name] = (name, True)
    if not added:
        return
    reserved = round(100 * len(added) / (len(existing) + len(added)))
    amounts = _apportion_percentages(existing, 100 - reserved)
    amounts.update(_apportion_percentages({key: 1 for key in added}, reserved))
    targets.update({key: pct / 100 for key, pct in amounts.items()})
    for key, (name, is_broad) in added.items():
        row = {"key": key, "kind": "genre", "name": name, "share": 0.0, "target": amounts[key] / 100}
        if is_broad:
            row["broad"] = True
        axes.append(row)


def rebalance(axes, targets, axis, share):
    """Store an independent artist weight or keep a genre/era pin and apportion siblings."""
    kind, name = axis.split(":", 1)
    if not any(a["key"] == axis for a in axes):
        display_name, is_broad = _genre_axis_fields(name) if kind == "genre" else (name, False)
        row = {"key": axis, "kind": kind, "name": display_name, "share": 0.0, "target": share}
        if kind == "artist":
            row["artist_key"] = name
        elif is_broad:
            row["broad"] = True
        axes.append(row)
    pct = max(0, min(100, round(share * 100)))
    targets[axis] = pct / 100
    if kind == "artist":
        return
    siblings = {a["key"]: targets.get(a["key"], a.get("balance_pct", a.get("share", 0.0) * 100) / 100)
                for a in axes if a["kind"] == kind and a["key"] != axis}
    siblings.update({key: value for key, value in targets.items()
                     if key.startswith(kind + ":") and key != axis})
    if siblings:
        targets.update({key: value / 100 for key, value in
                        _apportion_percentages(siblings, 100 - pct).items()})
