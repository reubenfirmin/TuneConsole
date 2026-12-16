"""Library pools built only after clicking an unfilled Home mix."""
from yt_playlist.rec import home_themes, home_vibe, mode_rules as mode_surfaces, pool_selection, rec_params


def _calculate(store, now, parameters):
    lane = parameters["lane"]
    # Date bands also draw from Explore. Filter all current placements before
    # choosing a card so a less common genre can still fill it.
    slot = ('home', 'all', 'explore' if lane == 'temporal' else lane)
    ranked, _ = store.recommendations.complete_candidates([slot])
    tracks = [track for track in ranked.get(slot, ()) if not track['_radio_fresh']]
    tracks = home_themes.matching_genres(store, tracks, include=parameters["include_genres"],
                                       avoid=parameters["avoid_genres"])
    if tracks:
        store.recommendations.explain_candidates(slot, tracks)
    return tracks


def pick(store, now, parameters, exclude_keys=()):
    if preset := home_vibe.current(store, now):
        from yt_playlist.rec import vibe_pools
        lane = parameters['lane']
        if lane == 'temporal':
            lane = f"temporal:{parameters['epoch'] % 3}"
        return vibe_pools.pick(store, now, preset, lane, exclude_keys,
                               include_genres=parameters['include_genres'], avoid_genres=parameters['avoid_genres'])
    cached = store.rec_proposals.get_proposals(f"home_pool:{parameters['lane']}") or {}
    if cached.get("parameters") != parameters:
        return []
    dao = store.rec_query
    blocked = set(exclude_keys) | store.rec_model.suppressed_keys("for_you", now)
    owned, muted = dao.library_keys(), store.rec_model.muted_artists()
    weights = store.rec_model.get_weights(now=now, revert_halflife_d=rec_params.get_param(store, "weight_revert_halflife_d"))
    tracks = home_themes.matching_genres(store, cached["tracks"], include=parameters["include_genres"],
                                        avoid=parameters["avoid_genres"])
    if parameters['lane'] == 'comfort':
        from yt_playlist.rec.eligibility import comfort_tracks
        tracks = comfort_tracks(store, tracks, now)
    tracks = list(store.artists.credited_rows(tracks))
    axes = store.genres.feature_axes(t.get('genre') for t in tracks)
    cuts = mode_surfaces.bundle_metadata(store).get('year_cuts') if parameters['lane'] == 'temporal' else None
    return pool_selection.library_values(tracks, owned, blocked, muted, weights, axes, parameters, cuts,
        int(rec_params.get_param(store, 'modes_artist_cap')), int(rec_params.get_param(store, 'modes_album_cap')))
