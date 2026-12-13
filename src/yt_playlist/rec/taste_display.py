"""Read-only transparency view of the recommendation model for the Taste page.

Pure calculations over supplied model, evidence and configuration values.

Listening styles show the NOW and TODAY balance alongside library coverage.
Facet weights show temporary steering, RECENT evidence and the PERMANENT baseline.
Recent sound compares the TODAY and RECENT track-scoring directions.
"""
from collections import Counter, defaultdict
import math

import numpy as np

from yt_playlist.core.rec_model_policy import SESSION_IDLE_S, WEIGHT_MIN, WEIGHT_MAX
from yt_playlist.rec.permanent_taste import MAX_DAYS, MIN_DAYS, MIN_SUPPORT
from yt_playlist.rec import transient_math as transient
from yt_playlist.rec.transient import CompletedPlay, DatedPlay, source_age, source_confidence
from yt_playlist.util.genre_catalog import canonical_name, family_label


def _axis_rows(prefix, shares, weights, standing, leans, fparams, session=None):
    """One row per facet on an axis, carrying the EXACT multiplier chain `score_weights._axis_mult` applies:

        effective = permanent_weight x standing_lean x transient_mult

    No clamping is re-applied here. Each factor is already bounded where it is produced (genre
    weights at set_weight, the facet multiplier inside transient.facet_multiplier), so re-clamping
    would show the user a number the ranker never used.
    """
    rows = []
    for name, share in shares:
        token = f"{prefix}:{name}"
        pw = weights.get(token, 1.0)
        active = (session or {}).get(token) if pw != 0. else None
        sl = standing.get(token, 1.0)
        tlean = leans.get(token, 0.0)
        tmult = transient.facet_multiplier(tlean, *fparams)
        rows.append({"name": name, "share": share,
                     "permanent_weight": pw, "standing_lean": sl, "lasting": pw * sl, "session_weight": active,
                     "transient_lean": tlean, "transient_mult": tmult,
                     "effective": (pw if active is None else active) * sl * tmult})
    return rows


def source_weights(weights, records, now, *, halflife, lane_definitions, lane_default, session=None):
    """Source controls without loading the facet, style, or learning diagnostics."""
    lanes = []
    for name, label, help_text in lane_definitions:
        record = records.get(f"lane:{name}")
        weight = weights.get(f"lane:{name}", lane_default)
        saved = record["weight"] if record else lane_default
        updated = record["updated_at"] if record else None
        lanes.append({"name": name, "label": label, "help": help_text, "weight": weight,
                      "session": f"lane:{name}" in (session or {}),
                      "saved_weight": saved, "has_record": record is not None,
                      "updated_at": updated,
                      "age_days": max(0.0, (now - updated) / 86400) if updated is not None else None,
                      "fade_delta": weight - saved})
    return {"lanes": lanes, "lane_weight_halflife_days": halflife}


def group_label(label):
    """Capitalize the musical description without recasing its artist cue."""
    description, separator, artists = label.partition(' (')
    if description.startswith('Music like '):
        description = 'Music Like ' + description.removeprefix('Music like ')
    else:
        description = canonical_name(description)
        words = []
        for word in description.split():
            if word.islower():
                canonical = canonical_name(word)
                # A word within a combined label is not a standalone genre:
                # expanding "alternative" would repeat the following "rock".
                if ' ' not in canonical:
                    word = canonical
                word = word[:1].upper() + word[1:]
            words.append(word)
        description = ' '.join(words)
    return description + separator + artists


def _share_label(share):
    if 0 < share < .0001:
        return '<0.01%'
    return f'{share * 100:.2f}'.rstrip('0').rstrip('.') + '%'


def _graduation_change(entry, group_names=None):
    axis, _, name = entry["axis"].partition(":")
    if axis == "genre":
        name = canonical_name(family_label(name.removeprefix("other:")))
    elif axis == "era" and name.isdigit():
        name += "s"
    elif axis == 'group':
        name = group_label((group_names or {}).get(name, 'Earlier music group'))
    source_labels = {"play": "Listening", "like": "Likes", "dislike": "Dislikes",
                     "mood": "More/less requests", "vibe": "More/less requests",
                     "feedback": "Recommendation feedback", "slider": "Held adjustments",
                     "dated-support": "Repeated listening and choices"}
    # Dated support logs the applied ratio. Older threshold nudges log the
    # requested ratio, which can be capped, so their preceding weight is unknown.
    previous = (entry["new_weight"] / entry["factor"]
                if entry["source"] == "dated-support" and entry["factor"] > 0 else None)
    precision = 2
    # Keep the usual two decimals, increasing both sides only when rounding
    # would conceal a real change.
    if previous is not None and previous != entry['new_weight']:
        while f'{previous:.{precision}f}' == f'{entry["new_weight"]:.{precision}f}':
            precision += 1
    return {"id": entry["id"], "name": name or entry["axis"], "axis": axis,
            "direction": "boost" if entry["factor"] > 1 else "reduction" if entry["factor"] < 1 else "neutral",
            "factor": entry["factor"], "new_weight": entry["new_weight"],
            "previous_weight": previous,
            "previous_weight_label": f'{previous:.{precision}f}×' if previous is not None else None,
            "new_weight_label": f'{entry["new_weight"]:.{precision}f}×',
            "change_percent": (entry["factor"] - 1) * 100 if previous is not None else None,
            "source": source_labels.get(entry["source"], "Other feedback"),
            "support": entry["score"], "dated": entry["source"] == "dated-support",
            "updated_at": entry["created_at"]}


def overview(bd, *, modes, shares, n, current_modes, profiles=None, coverage, changes, group_names=None):
    """Only the three Overview readings; no training baskets, pools, or ranking diagnostics."""
    library = _permanent_mode_shares(modes)
    shifts = []
    if shares:
        for color, mode in enumerate(modes):
            mid = mode["mode_id"]
            recent, saved = shares.get(mid, 0.0), library.get(mid, 0.0)
            if recent <= 0:
                continue
            label = profiles[mid]["title"] if profiles and mid in profiles else mode["label"]
            shifts.append({"label": group_label(label), "color_idx": color,
                           "recent_label": _share_label(recent), "library_label": _share_label(saved),
                           "recent": recent, "library": saved, "delta": recent - saved})
    shifts.sort(key=lambda r: -abs(r["delta"]))
    # A batch can contain many increases before its decreases. Limit each
    # direction separately so the newest batch cannot hide all the decreases.
    updates, counts = [], Counter()
    for entry in changes:
        direction = 'boost' if entry['factor'] > 1 else 'reduction' if entry['factor'] < 1 else 'neutral'
        if direction != 'neutral' and counts[direction] < 3:
            updates.append(_graduation_change(entry, group_names))
            counts[direction] += 1
    return {"genres": [{"name": name, "share": share} for name, share in
                       sorted(bd["families"].items(), key=lambda x: -x[1])],
            "recent": {"shifts": shifts[:3], "n": n, "styles_current": bool(current_modes),
                       "has_styles": bool(modes),
                       "coverage": coverage, "changes": updates}}


def _attach_graduation(rows, prefix, theme, thr):
    for r in rows:
        score = theme.get(f"{prefix}:{r['name']}", 0.0)
        r["graduation"] = {"score": score, "threshold": thr,
                           "frac": max(-1.0, min(1.0, score / thr)) if thr else 0.0}
    return rows


def _ribbon_segments(shares, modes):
    """{mode_id: share} + the active-mode list -> ribbon segment dicts, each carrying `color_idx`
    (its position in `modes`, NOT in the ribbon) so the same taste mode is the same color in the
    NOW, SESSION and PERMANENT ribbons even when a mode is missing from one of them."""
    total = sum(shares.values()) if shares else 0.
    if not total:
        return []
    return [{"mode_id": m["mode_id"], "label": m["label"], "share": shares[m["mode_id"]] / total, "color_idx": i}
            for i, m in enumerate(modes) if m["mode_id"] in shares]


def _permanent_mode_shares(modes):
    """Each active taste mode's share of the clustered library, by mode size. This is the PERMANENT
    reading on the modes axis: the durable shape of your taste in mode space, the thing NOW and
    SESSION are transient departures from."""
    total = sum(m["size"] for m in modes)
    return {m["mode_id"]: m["size"] / total for m in modes if m["size"]} if total else {}


def mode_layers(modes, *, now_shares, now_n, current_modes, session_shares, session_n,
                evidence, session_half, minimum) -> dict:
    """The modes axis, read at three timescales - the only axis on which NOW and SESSION exist.

    All three readings are shares over the SAME active-mode list, so they stack: PERMANENT is the
    durable shape of your taste, SESSION is this sitting's balance, NOW is the last few hours. NOW
    and SESSION are confidence-gated (`now_min_events` distinct played keys with a known sound);
    below the gate they report nothing rather than a weak guess, and `segments` is empty.
    """
    # The saved grouping remains meaningful when enrichment changes the content space. Do not
    # classify new plays against stale centroids, but keep that last library portrait visible.
    return {
        "modes": modes,
        "styles_current": bool(current_modes),
        "now": {"segments": _ribbon_segments(now_shares, modes), "n": now_n},
        "session": {"segments": _ribbon_segments(session_shares, modes), "n": session_n,
                    "halflife_h": session_half},
        "permanent": {"segments": _ribbon_segments(_permanent_mode_shares(modes), modes),
                      "n": sum(m["size"] for m in modes)},
        "min_events": int(minimum),
        "evidence": evidence,
    }


def _sources(now, *, mood_events, plays, likes, skips, half, weights):
    """#85: there is no longer a single rank-based recency alpha blending these sources - each one
    fades independently on its own wall-clock half-life (transient.decay_weight). Report those
    half-lives instead so the page states the real per-source decay, not a retired blend knob."""
    mood_pos = mood_neg = 0
    for _ts, direction, _keys in mood_events:
        if direction > 0:
            mood_pos += 1
        elif direction < 0:
            mood_neg += 1

    source_pairs = {
        "mood": [("", ts) for ts, direction, _keys in mood_events if direction],
        "play": plays, "like": likes, "skip": skips,
    }
    effective, remaining = {}, {}
    for source, pairs in source_pairs.items():
        total = faded = 0.0
        for _, at in pairs:
            weight = weights[source] * source_confidence(at)
            total += weight
            faded += weight * transient.decay_weight(source_age(now, at), half[source])
        effective[source] = faded
        remaining[source] = faded / total if total else None
    latest = min((source_age(now, ts) for pairs in source_pairs.values() for _k, ts in pairs), default=None)
    return {
        "mood_pos": mood_pos, "mood_neg": mood_neg,
        "plays": len(plays), "likes": len(likes), "skips": len(skips),
        "halflife_days": half,
        "effective": effective, "remaining": remaining,
        "dated_plays": sum(isinstance(ts, DatedPlay) for _key, ts in plays),
        "latest_age_h": max(0.0, latest / 3600.0) if latest is not None else None,
    }


def recent_activity(now, *, mood_events, plays, likes, skips, half, weights, horizon):
    """Show the evidence used for Recent taste and how much of its influence remains."""
    batches = (
        ("play", "Plays", [(at, 1, [key]) for key, at in plays]),
        ("like", "Likes", [(at, 1, [key]) for key, at in likes]),
        ("mood", "More/less requests", [(at, direction, keys) for at, direction, keys in mood_events if direction]),
        ("skip", "Skips", [(at, -1, [key]) for key, at in skips]),
    )
    activity, events = [], []
    for key, title, batch in batches:
        original = faded_total = 0.
        observations = []
        for at, direction, keys in batch:
            dated = isinstance(at, DatedPlay)
            completed = isinstance(at, CompletedPlay)
            age = source_age(now, at)
            initial = abs(direction) * weights[key] * source_confidence(at) if keys else 0.
            faded = initial * transient.decay_weight(age, half[key])
            original += initial
            faded_total += faded
            observations.append((age, initial))
            events.append({"kind": key, "keys": keys, "direction": direction, "age": age,
                           "strength": faded, "original": initial,
                           "at": at.at if completed else (None if dated else at),
                           "completed_generated": completed,
                           "day": at.day if dated else None,
                           "source": at.source if dated else None,
                           "confidence": source_confidence(at)})
        days_count = int(horizon)
        if days_count < 0:
            trend = []
        else:
            half_d = half[key]
            step_decay = 0.5 ** (1.0 / half_d)
            buckets = [0.0] * (days_count + 1)
            for age, initial in observations:
                if age < 0:
                    continue
                day_idx = min(days_count, int(age // 86400))
                buckets[day_idx] += initial * transient.decay_weight(age - day_idx * 86400, half_d)
            trend = []
            acc = 0.0
            for days_ago in range(days_count, -1, -1):
                acc = acc * step_decay + buckets[days_ago]
                trend.append(acc)
        activity.append({"key": key, "title": title, "count": len(batch),
                         "half_days": half[key],
                         "remaining": faded_total / original if original else None,
                         # An observed history, sampled at the end of each day. Older signals
                         # continue to contribute after newer ones arrive.
                         "trend": trend})
    return {"activity": activity, "events": sorted(events, key=lambda event: event["age"]), "horizon": horizon}


def learning_progress(*, threshold, entries, choices, weight_sources, changes, dated=False, group_names=None) -> dict:
    """Search all saved facets and show the observations behind each baseline weight."""
    groups = {axis: {"axis": axis, "title": title, "rows": []} for axis, title in
              (("artist", "Artists"), ("genre", "Genres"), ("era", "Eras"))}
    for entry in entries:
        axis, separator, name = entry["facet"].partition(":")
        if not separator:
            axis, name = "other", entry["facet"]
        if axis == 'group':
            name = (group_names or {}).get(name)
            if name is None:
                continue
        if axis not in groups:
            title = {'lane': 'Recommendation categories', 'group': 'Music groups',
                     'journey': 'Playlist flow'}.get(axis, 'Other preferences')
            groups[axis] = {"axis": axis, "title": title, "rows": []}
        if axis == "genre":
            name = family_label(name.removeprefix("other:"))
        elif axis == "era" and name.isdigit():
            name += "s"
        elif axis == 'journey':
            name = name.replace('_', ' ').capitalize()
        score = entry["score"]
        row = {
            "facet": entry["facet"], "name": name,
            "direction": "boost" if score > 0 else "reduction" if score < 0 else "neutral",
            "score": score, "updated_at": None if dated else entry["updated_at"],
        }
        if dated:
            weight = entry["weight"]
            row.update({name: entry[name] for name in ("days", "deliberate_days", "last_day", "weight")})
            row["support_capacity"] = MAX_DAYS
            row["support_percent"] = max(0., min(100., abs(score) / MAX_DAYS * 100.))
            days = entry["days"]
            choice_days = entry["deliberate_days"]
            tendency = entry.get("direction", 1 if score > 0 else 0)
            # This browser is ordered by activity. Its filters follow the retained
            # evidence, which can differ from an earlier saved weight.
            row["direction"] = "boost" if tendency > 0 else "reduction" if tendency < 0 else "neutral"
            missing = []
            if days < MIN_DAYS:
                remaining = MIN_DAYS - days
                missing.append(f"listening or choices on {remaining} more separate "
                               + ("day" if remaining == 1 else "days"))
            if not choice_days:
                missing.append("a day with a like, confirmed choice, or repeated More/Less request")
            if score < MIN_SUPPORT:
                remaining = MIN_SUPPORT - score
                missing.append(f"another {remaining:g} from listening or choices")
            # A retained day supplies at most one vote. Explain the weighted total
            # alongside the real days and choices; it is not a count of plays.
            row["reason"] = (
                (f"Recommendations currently favor {'more' if weight > 1. else 'less'} of this music "
                 f"at ×{weight:.2f}. " if weight != 1. else "")
                + (f"Listening or choices favored {'more' if tendency > 0 else 'less'} of this music "
                 f"on {days} separate {'day' if days == 1 else 'days'}; "
                 if tendency else "Listening and choices are balanced; ")
                + f"{choice_days} included a like, confirmed choice, or repeated More/Less request. "
                + (f"Together, these days add up to {score:g} toward "
                 f"{'more' if tendency > 0 else 'less'} of this music. "
                 if tendency else "Opposing choices cancel each other out. ")
                + "The dial shows retained activity, not the size of the change in recommendations. "
                + f"Recommendations can change after at least {MIN_SUPPORT:g} in total from "
                f"{MIN_DAYS} separate days, including a like or confirmed choice. "
                "Only one contribution counts per day: a play adds 0.25, "
                "a first choice adds 0.5, and a like or confirmed/repeated choice adds 1. "
            )
            if weight == 1. and missing:
                row["reason"] += "To change recommendations, this activity still needs " + ", ".join(missing) + "."
            elif weight != 1. and missing:
                row["reason"] += "The saved adjustment still applies even though less of its supporting activity remains in the dial."
            if entry.get("opposing_days"):
                row["reason"] += " Conflicting choices offset each other."
        else:
            direction = ("more" if score > 0 else "less" if score < 0 else None)
            row["reason"] = (
                f"Earlier listening and choices leaned toward {direction} of this music ({score:+g}). "
                if direction else f"Earlier listening and choices were balanced ({score:+g}). ")
            row["reason"] += f"At least {threshold:g} was needed for a saved change."
        groups[axis]["rows"].append(row)
    for group in groups.values():
        group["rows"].sort(key=lambda row: (row["name"].casefold(), row["facet"]))
        if dated:
            group["rows"].sort(key=lambda row: row["last_day"] or "", reverse=True)
        else:
            group["rows"].sort(key=lambda row: row["updated_at"], reverse=True)

    weight_sources = {**weight_sources, "lanes": sorted(weight_sources["lanes"],
        key=lambda row: (row["updated_at"] is None, -(row["updated_at"] or 0), row["label"]))}
    return {"groups": list(groups.values()), "dated": dated, "support_capacity": MAX_DAYS,
            "weight_range": {"min": WEIGHT_MIN, "max": WEIGHT_MAX},
            "choices": {"rows": choices, "total": len(choices),
                        "offered": sum(row["offered"] for row in choices),
                        "picked": sum(row["picked"] for row in choices)},
            "source_weights": weight_sources, "changes": [_graduation_change(entry, group_names) for entry in changes]}


def model_transparency(*, sources, weights, standing, leans, theme, fparams, graduation_threshold,
                       bd, era_shares, artist_shares, modes, activity_sources, session=None, support=None) -> dict:
    """The cheap transparency payload: the per-facet multiplier chain on each axis (genre family /
    era decade / artist), the modes axis at all three timescales it exists on, lanes,
    sources, and the graduation funnel. Expensive panels (embedding/recall, playlist contexts,
    centroid tilt) are separate (playlist_influence_panel / centroid_tilt_panel), htmx-lazy on the page."""
    fam_shares = sorted(bd["families"].items(), key=lambda x: -x[1])
    genres = _attach_graduation(_axis_rows("genre", fam_shares, weights, standing, leans, fparams, session),
                                "genre", theme, graduation_threshold)
    eras = _attach_graduation(
        _axis_rows("era", era_shares, weights, standing, leans, fparams, session),
        "era", theme, graduation_threshold)
    artists = _attach_graduation(
        _axis_rows("artist", artist_shares, weights, standing, leans, fparams, session),
        "artist", theme, graduation_threshold)

    return {
        "genres": genres, "eras": eras, "artists": artists,
        "modes": modes,
        **sources,
        "n_families": bd["n_families"],
        # #85: no "freshness" key any more - the old sync-staleness relax of the whole transient read
        # is gone; each source in `sources` now fades independently on its own wall-clock half-life.
        "sources": activity_sources,
        "routing": [
            {"layer": "NOW", "timescale": "Active session",
             "evidence": f"Uses what you play during the current session. The session ends when the player closes or "
                         f"after {SESSION_IDLE_S // 60} minutes of inactivity. Temporary controls take effect when set.",
             "consumers": "Helps choose music groups for Home’s Mix tapes and rank tracks for mixes and On Air."},
            {"layer": "TODAY", "timescale": "Since local midnight",
             "evidence": f"Uses today’s timestamped plays. Each play’s influence halves every "
                         f"{modes['session']['halflife_h']:g} hours. The window resets at local midnight.",
             "consumers": "Favors tracks similar to today’s listening. It also helps choose groups when NOW is quiet."},
            {"layer": "RECENT", "timescale": "Days to weeks",
             "evidence": "Uses recent plays, likes, More/less like this requests, and skips. Each type of activity fades on its own schedule.",
             "consumers": "Shifts how strongly similar sounds, genres, eras, and artists rank."},
            {"layer": "PERMANENT", "timescale": "Saved preferences",
             "evidence": "Carries saved preferences and patterns learned across several days into the next session.",
             "consumers": "Sets the long-term starting point for what fits your taste, including discovery picks."},
        ],
        "dated_support": support is not None,
        "funnel": ([{"facet": f, **row, "frac": row["progress"]}
                    for f, row in sorted(support.items(), key=lambda item: (-item[1]["support"], item[0]))]
                   if support is not None else [{"facet": f, "score": s, "threshold": graduation_threshold,
                    "frac": max(-1.0, min(1.0, s / graduation_threshold))}
                   for f, s in sorted(theme.items(), key=lambda x: -abs(x[1]))]),
        "facet_mult_min": fparams[1], "facet_mult_max": fparams[2],
    }


def engine_panel(count, dimension, method, *, default_dimension) -> dict:
    """The track similarity model's technical setup, without loading vectors or taste contexts."""
    return {"vectors": count, 'dim': int(dimension or default_dimension), 'method': method or 'auto'}


def playlist_influence_panel(pt, stats, genres_by_pid, axes_by_pid, top=8) -> dict:
    """Above-average influences, with shares measured against the whole allocation.

    Equal weights and a single history fallback have no relative influence to explain.
    Compare with the actual mean rather than imposing a taste/confidence cutoff. Keep
    every other positive weight in the remainder, including sources beyond the display limit.
    """
    def share_label(weight, precision=1):
        smallest = 10 ** (-precision - 2)
        return (f"<{smallest * 100:g}%" if 0 < weight < smallest else
                f"{weight * 100:.{precision}f}".rstrip("0").rstrip(".") + "%")

    panel = {"contexts": [], "segments": [], "contexts_total": 0, "active_total": 0,
             "playlist_total": 0, "unplayed_total": 0, "basis": "equal", "top_count": 0,
             "top_share": "0%", "other": None, "show": False}
    if not pt:
        return panel
    pids = [pt.pids[i] if i < len(pt.pids) else None for i in range(len(pt.titles))]
    sources = getattr(pt, "sources", [{"kind": "playlist" if pid is not None else "history"} for pid in pids])
    order = sorted((i for i, weight in enumerate(pt.weights) if weight > 0),
                   key=lambda i: (-float(pt.weights[i]), pt.titles[i].casefold()))
    playlist_total = sum(pids[i] is not None for i in order)
    basis = ("listening" if not playlist_total else
             "plays" if any(stats.get(pid, (None, 0))[1] for pid in pids) else "equal")
    panel.update(contexts_total=len(pt.titles), active_total=len(order), playlist_total=playlist_total,
                 unplayed_total=len(pt.titles) - len(order), basis=basis)
    if any(source["kind"] not in {"playlist", "history"} for source in sources):
        panel["basis"] = "interests"
    if not order:
        return panel
    average = sum(float(pt.weights[i]) for i in order) / len(order)
    # Ignore floating-point normalization noise, not genuine differences in influence.
    above_average = [i for i in order if float(pt.weights[i]) > average
                     and not math.isclose(float(pt.weights[i]), average, rel_tol=1e-12, abs_tol=0.)]
    shown = above_average[:top]
    if not shown:
        return panel

    def comparison(weight):
        ratio = f"{weight / average:.1f}".removesuffix(".0")
        return "above average" if ratio == "1" else f"about {ratio}× average"

    panel.update(show=True, average_share=share_label(average, precision=2),
                 strongest_comparison=comparison(float(pt.weights[order[0]])),
                 top_count=len(shown),
                 top_share=share_label(sum(float(pt.weights[i]) for i in shown)))
    offset = 0.0
    for i in shown:
        pid, weight = pids[i], float(pt.weights[i])
        raw_genres = genres_by_pid.get(pid, [])
        genre_axes = axes_by_pid.get(pid, {})
        families = Counter(genre_axes[g][0] for g in raw_genres if g)
        genres = [name for name, _ in sorted(families.items(), key=lambda row: (-row[1], row[0]))[:2]]
        context = {"pid": pid, "title": pt.titles[i], "weight": weight,
                   "percent": weight * 100, "percent_label": share_label(weight), "offset": offset,
                   "comparison": comparison(weight),
                   "genre": genres[0] if genres else "", "genres": genres,
                   "listens": stats.get(pid, (None, 0))[1] if pid is not None else None,
                   "is_other": False, "source": sources[i]}
        panel["contexts"].append(context)
        offset += weight * 100
    panel["segments"] = list(panel["contexts"])
    remaining = order[len(shown):]
    if remaining:
        weight = sum(float(pt.weights[i]) for i in remaining)
        title = "Other source" if len(remaining) == 1 else f"Other {len(remaining)} sources"
        panel["other"] = {"title": title, "weight": weight,
                          "count": len(remaining),
                          "percent": weight * 100, "percent_label": share_label(weight), "offset": offset,
                          "is_other": True, "pid": None, "genres": []}
        panel["segments"].append(panel["other"])
    return panel


def centroid_tilt_panel(vectors, index, *, tilts, genres, genre_axes, family_labels, activity, horizon_days,
                        top=6) -> dict:
    """Select rows by tagged activity and compare the two scoring directions to the same examples."""
    panel = {'families': [], 'has_session': tilts['session'] is not None,
             'has_transient': tilts['transient'] is not None, 'horizon_days': horizon_days}
    families = {key: genre_axes[genre][0] for key, genre in genres.items()
                if genre in genre_axes and genre_axes[genre][0]}
    active = set().union(*(keys for period in activity.values() for keys in period.values()))
    active_counts = Counter(families[key] for key in active if key in families)
    if not active_counts:
        return panel

    labels = {**family_labels, 'other:hi nrg': 'Hi-NRG'}
    reference = defaultdict(list)
    for key, family in families.items():
        labels.setdefault(family, genres[key])
        if key in index:
            reference[family].append(index[key])

    counts = {layer: {kind: Counter(families[key] for key in keys if key in families)
                      for kind, keys in sources.items()} for layer, sources in activity.items()}
    selected = sorted(active_counts, key=lambda family: (-active_counts[family], labels[family].casefold()))[:top]
    for family in selected:
        rows = reference[family]
        centroid = vectors[rows].mean(0) if rows else None
        length = np.linalg.norm(centroid) if centroid is not None else 0
        unit = centroid / (length + 1e-9) if length else None
        row = {'name': family, 'label': labels[family], 'examples': len(rows)}
        for layer, tilt in tilts.items():
            row[layer] = float(unit @ tilt) if unit is not None and tilt is not None else None
            row[f'{layer}_activity'] = {kind: by_family[family] for kind, by_family in counts[layer].items()
                                        if by_family[family]}
        panel['families'].append(row)
    # One signed scale across every genre and both windows. Keep small readings
    # legible without turning each row's strongest result into a full-scale match.
    largest = max((abs(row[layer]) for row in panel['families'] for layer in tilts
                   if row[layer] is not None), default=0.)
    unit = 10 ** math.floor(math.log10(largest)) if largest else 1.
    extent = math.ceil(largest / unit) * unit if largest else 1.
    panel['scale'] = extent
    for row in panel['families']:
        for layer in tilts:
            row[f'{layer}_position'] = (50 + row[layer] / extent * 50
                                       if row[layer] is not None else None)
    return panel
