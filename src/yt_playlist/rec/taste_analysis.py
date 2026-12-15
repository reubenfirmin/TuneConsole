"""Taste analysis: summaries of the library's taste, covering breadth, era spread,
the Home fingerprint, and per-playlist facets/diversity. A leaf below scoring (imports no scoring)."""
import math

from yt_playlist.rec import mix_tuning, rec_params, transient


def library_summary(store):
    return store.rec_proposals.library_taste_summary() or {
        'breadth': {'families': {}, 'breadth': 0, 'n_families': 0, 'n_tagged': 0},
        'eras': [], 'genre_plays': {}, 'genre_options': [],
    }


def prepared_breadth(store) -> dict:
    """Use the precomputed Job.LIBRARY_TASTE breadth summary when present, else compute live."""
    summary = store.rec_proposals.library_taste_summary()
    if summary and isinstance(summary.get('breadth'), dict):
        return summary['breadth']
    return taste_breadth(store)


def prepared_eras(store) -> list:
    """Use the precomputed Job.LIBRARY_TASTE era distribution when present, else compute live."""
    summary = store.rec_proposals.library_taste_summary()
    if summary and 'eras' in summary:
        return summary['eras']
    return era_distribution(store)


def prepare_library_summary(store, now):
    from yt_playlist.rec import home_themes

    with store.read_view(seconds=None) as reader:
        facets = reader.rec_query.play_weighted_facets(reader.rec_query.play_counts())
        genres = facets['genres']
        summary = {'breadth': taste_breadth(reader, genre_plays=genres),
                   'eras': era_distribution(reader, era_plays=facets['eras']),
                   'genre_plays': genres,
                   'genre_options': home_themes.genre_options(reader, genre_plays=genres)}
    store.rec_proposals.publish_library_taste_summary(summary, now)
    return summary


def era_distribution(store, *, era_plays=None) -> list:
    """Decades present in the library, by play-weighted share, most-prominent first."""
    dist = store.rec_query.era_play_distribution() if era_plays is None else era_plays
    total = sum(dist.values())
    if not total:
        return []
    return sorted(((d, c / total) for d, c in dist.items()), key=lambda x: -x[1])


def _fingerprint_inputs(store, now, prepared=None):
    """Acquisition: every store-derived input `_compute_fingerprint` needs. Call only on an
    already-resolved reader (after the read-view recursion in `taste_fingerprint`)."""
    bd = prepared["breadth"] if prepared is not None else taste_breadth(store)
    expired = mix_tuning.expiry(store, now)['ordinary']
    return dict(
        bd=bd,
        w=store.rec_model.get_weights(now=now, revert_halflife_d=rec_params.get_param(store, "weight_revert_halflife_d")),
        leans={} if expired else store.rec_model.get_leans(),
        hidden=set() if expired else store.rec_model.hidden_facets(),
        tleans=prepared["transient"] if prepared is not None else transient.facet_leans(store, now),
        fgain=rec_params.get_param(store, "facet_gain"),
        fmin=rec_params.get_param(store, "facet_mult_min"),
        fmax=rec_params.get_param(store, "facet_mult_max"),
        family_members=store.genres.family_members(bd['families']),
        era_shares=prepared["eras"] if prepared is not None else era_distribution(store),
        bias=0 if expired else rec_params.get_param(store, "breadth_bias"),
        tuning_remaining=mix_tuning.remaining(store, now),
    )


def _compute_fingerprint(inputs) -> dict:
    """Pure: the fingerprint's families/eras/breadth, from already-acquired weights, leans and
    shares (`inputs`, from `_fingerprint_inputs`). See `taste_fingerprint` for the full contract."""
    bd, w, leans, hidden = inputs["bd"], inputs["w"], inputs["leans"], inputs["hidden"]
    tleans, fgain, fmin, fmax = inputs["tleans"], inputs["fgain"], inputs["fmin"], inputs["fmax"]
    family_members, bias = inputs["family_members"], inputs["bias"]

    def _live(axis, effective):
        """Where the live transient model puts this axis right now: effective x facet multiplier,
        clamped to the bar's [GENRE_MIN, GENRE_MAX] scale. 'active' is False when there is no
        meaningful live lean (so the bar can hide the marker)."""
        lean = tleans.get(axis, 0.0)
        tmult = transient.facet_multiplier(lean, fgain, fmin, fmax)
        live = max(rec_params.GENRE_MIN, min(rec_params.GENRE_MAX, effective * tmult))
        return live, abs(lean) > 1e-6

    def _subs(fam):
        """A family's drill-down members: its subgenres MINUS the family token itself (no self-dupe),
        minus any the user hid, minus any that already carry a lean: a leaned/added subgenre is
        promoted to its own top-level bar, so it never shows in both places."""
        out = []
        for sub in family_members.get(fam, ()):
            ax = f"genre:{sub}"
            if sub == fam or ax in hidden or ax in leans:
                continue
            eff = max(rec_params.GENRE_MIN, min(rec_params.GENRE_MAX, w.get(ax, 1.0) * leans.get(ax, 1.0)))
            live, active = _live(ax, eff)
            out.append({"name": sub, "axis": ax, "effective": eff, "live": live, "live_active": active})
        return out

    families = []
    for f, share in sorted(bd["families"].items(), key=lambda x: -x[1]):
        if f"genre:{f}" in hidden:
            continue
        ax = f"genre:{f}"
        eff = max(rec_params.GENRE_MIN, min(rec_params.GENRE_MAX, w.get(ax, 1.0) * leans.get(ax, 1.0)))
        live, active = _live(ax, eff)
        subs = _subs(f)
        families.append({"name": f, "share": share, "weight": w.get(ax, 1.0),
                         "effective": eff, "live": live, "live_active": active,
                         "pinned": ax in leans, "subgenres": subs, "expandable": bool(subs)})
    eras = []
    for d, share in inputs["era_shares"]:
        if f"era:{d}" in hidden:
            continue
        ax = f"era:{d}"
        eff = max(rec_params.GENRE_MIN, min(rec_params.GENRE_MAX, w.get(ax, 1.0) * leans.get(ax, 1.0)))
        live, active = _live(ax, eff)
        eras.append({"name": d, "share": share, "weight": w.get(ax, 1.0),
                     "effective": eff, "live": live, "live_active": active, "pinned": ax in leans})

    # Append pinned axes stored in leans but not present in the play-distribution lists at all.
    known_genre_names = {entry["name"] for entry in families}
    known_era_names = {entry["name"] for entry in eras}
    for axis, lean_val in leans.items():
        if axis in hidden:
            continue                                                 # removed from the panel; don't re-surface
        if axis.startswith("genre:"):
            name = axis[len("genre:"):]
            if name not in known_genre_names:
                weight = w.get(axis, 1.0)
                effective = max(rec_params.GENRE_MIN, min(rec_params.GENRE_MAX, weight * lean_val))
                live, active = _live(axis, effective)
                subs = _subs(name)
                families.append({"name": name, "share": 0.0, "weight": weight,
                                 "effective": effective, "live": live, "live_active": active,
                                 "pinned": True, "subgenres": subs, "expandable": bool(subs)})
                known_genre_names.add(name)
        elif axis.startswith("era:"):
            name = axis[len("era:"):]
            if name not in known_era_names:
                weight = w.get(axis, 1.0)
                effective = max(rec_params.GENRE_MIN, min(rec_params.GENRE_MAX, weight * lean_val))
                live, active = _live(axis, effective)
                eras.append({"name": name, "share": 0.0, "weight": weight,
                             "effective": effective, "live": live, "live_active": active, "pinned": True})
                known_era_names.add(name)

    # breadth = the *measured* spread (a backdrop the bar shows); breadth_bias = the user's current
    # focused<->eclectic steer that the draggable handle binds to (#7). has_steering gates the "Reset to
    # default" affordance: true whenever the user has steered (a lean), removed a bar (hidden), or moved
    # breadth off-center, i.e. there's something to reset.
    return {"families": families, "eras": eras, "breadth": bd["breadth"],
            "breadth_bias": bias,
            "has_steering": bool(leans) or bool(hidden) or bias != 0.0,
            "tuning_remaining": inputs["tuning_remaining"]}


def taste_fingerprint(store, now, *, prepared=None) -> dict:
    """Compact, legible 'you right now' for the Home header: top genre families, breadth, era lean.

    Each family/era carries its current steering weight so the header can render a draggable bar.
    Also includes 'effective' = permanent x standing lean, clamped to [GENRE_MIN, GENRE_MAX], which
    is what the slider THUMB binds to (the held steer the user experiences), plus 'live' = effective x
    the live transient facet multiplier (recent plays, likes, skips and mood), clamped the same way, which
    a separate MARKER binds to. Splitting them keeps the two independent mood signals (explicit steer
    vs. listen behavior) from overloading one bar position. 'live_active' is False when there is no
    meaningful live signal (e.g. a stale sync), so the bar can hide the marker.

    Pinned axes: 'pinned' is True for any family/era that has an explicit stored lean (set via
    /home/fingerprint/add or by steering its bar). The Home column always renders the top-by-share
    bars PLUS every pinned one, so an added bar shows even when it's a low-share PLAYED family (e.g.
    'rock-post', the family post-rock lives under) that ranks past the top few, not just a zero-play
    niche. A pinned axis not in the play distribution at all is appended with share=0.0.
    """
    if not getattr(store, '_read_only', False) and not store._lock.held_by_current_thread:
        with store.read_view() as reader:
            return taste_fingerprint(reader, now, prepared=prepared)
    return _compute_fingerprint(_fingerprint_inputs(store, now, prepared=prepared))


def playlist_facets(store, playlist_id) -> dict:
    """The mix's facets for the transient feedback panel: the genres, eras, and tracks present, each
    with the identity_keys to tilt toward/away. Genres are by descending presence; eras chronological.
    """
    if not getattr(store, '_read_only', False) and not store._lock.held_by_current_thread:
        with store.read_view() as reader:
            return playlist_facets(reader, playlist_id)
    keys = store.playlists.get_playlist_track_keys(playlist_id)
    dao = store.rec_query
    meta = store.rec_query.tracks_by_keys(keys)
    genres, decades = dao.track_genres(keys), dao.track_decades(keys)
    genre_axes = store.genres.feature_axes(genres.values())
    fam_keys, era_keys = {}, {}
    for k in keys:
        if k in genres:
            fam_keys.setdefault(genre_axes.get(genres[k], ('', None))[0], []).append(k)
        if k in decades:
            era_keys.setdefault(decades[k], []).append(k)
    return {
        "genres": [{"name": f, "keys": ks} for f, ks in sorted(fam_keys.items(), key=lambda x: -len(x[1]))],
        "eras": [{"name": d, "keys": ks} for d, ks in sorted(era_keys.items())],
        "tracks": [{"key": k, "title": meta[k]["title"], "artist": meta[k]["artist"]}
                   for k in keys if k in meta],
    }


def playlist_mood_state(store, playlist_id, now) -> int:
    """+1/-1 if there's an active *whole-mix* mood for this playlist, else 0. Persists until you change
    it (the transient signal no longer expires on a clock)."""
    keys = set(store.playlists.get_playlist_track_keys(playlist_id))
    if not keys:
        return 0
    for _created, direction, mkeys in store.rec_signals.recent_mood_events():   # newest-first
        if set(mkeys) == keys:                       # whole-mix feedback; first match is the latest
            return 1 if direction > 0 else -1
    return 0


def track_mood_states(store, now) -> dict:
    """Map identity_key -> +1/-1 for *per-track* mood signals (the "🔥 More / 🙅 Less like this" row
    levers), so a generated playlist can flag which rows you nudged. Those buttons seed a single key,
    so single-key events are exactly the per-track ones. Whole-mix and facet tilts (many keys) are
    excluded. Persists until changed; newest-first, so the first event seen for a key is the latest."""
    out = {}
    for _created, direction, mkeys in store.rec_signals.recent_mood_events():   # newest-first
        if len(mkeys) == 1 and mkeys[0] not in out:    # first match is the latest -> latest wins
            out[mkeys[0]] = 1 if direction > 0 else -1
    return out


def liked_landscape(rows, *, family_labels):
    """Show the same current likes through genre and likeness-group distributions.

    A missing genre or group stays in the denominator, never in a named region.
    """
    families, groups = {}, {}
    total = 0
    for family, group_id, group_name, count in rows:
        total += count
        if family:
            families[family] = families.get(family, 0) + count
        if group_id is not None and group_name:
            group = groups.setdefault(group_id, {'name': group_name, 'count': 0})
            group['count'] += count
    known = sum(families.values())
    mapped = sum(group['count'] for group in groups.values())
    family_rows = sorted(({'name': family_labels.get(key, key.replace('-', ' ').title()),
                           'count': count, 'share': 100 * count / known}
                          for key, count in families.items()), key=lambda row: (-row['count'], row['name'])) if known else []
    group_rows = sorted(({'id': group_id, 'name': group['name'], 'count': group['count'],
                          'share': 100 * group['count'] / mapped}
                         for group_id, group in groups.items()), key=lambda row: (-row['count'], row['name'])) if mapped else []
    def displayed(rows, denominator, limit, label):
        shown = rows[:limit]
        remainder = rows[limit:]
        if remainder:
            count = sum(row['count'] for row in remainder)
            shown = [*shown, {'name': f'{len(remainder)} other {label}', 'count': count,
                              'share': 100 * count / denominator, 'other': True}]
        return shown

    return {'total': total, 'genre_known': known, 'group_mapped': mapped,
            'families': displayed(family_rows, known, 8, 'families') if known else [],
            'groups': group_rows, 'group_count': len(group_rows)}


def liked_group_graph(landscape, definitions, crossings):
    """Attach current likes to the shared Library group relationships.

    Keep relationship scores at full precision.
    The heatmap displays only definitions with likes; unused definitions do not
    imply liked territory or supply indirect comparisons between liked groups.
    """
    counts = {row['id']: row['count'] for row in landscape['groups']}
    nodes = [{'id': group_id, 'name': group_name, 'likes': counts.get(group_id, 0)}
             for group_id, group_name in definitions]
    ids = {node['id'] for node in nodes}
    edges = [[left, right, likeness, support]
             for left, right, likeness, support in crossings
             if left in ids and right in ids and support > 0]
    return {'nodes': nodes, 'edges': edges}


def taste_breadth(store, *, genre_plays=None) -> dict:
    """Play-weighted genre family shares and their normalized evenness."""
    if not getattr(store, '_read_only', False) and not store._lock.held_by_current_thread:
        with store.read_view() as reader:
            return taste_breadth(reader, genre_plays=genre_plays)
    fams: dict = {}
    dist = store.rec_query.genre_play_distribution() if genre_plays is None else genre_plays
    axes = store.genres.feature_axes(dist)
    for genre, c in dist.items():
        family = axes.get(genre, ('', None))[0]
        fams[family] = fams.get(family, 0) + c
    total = sum(fams.values())
    if total == 0 or len(fams) <= 1:
        return {"breadth": 0.0, "n_families": len(fams),
                "families": {f: 1.0 for f in fams}, "n_tagged": total}
    shares = {f: c / total for f, c in fams.items()}
    entropy = -sum(p * math.log(p) for p in shares.values())
    return {"breadth": entropy / math.log(len(fams)), "n_families": len(fams),
            "families": shares, "n_tagged": total}
