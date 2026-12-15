"""Independent discovery/revisit preparation and helpers for the live Home board.

Mix Tape cards are assembled from published ranks and current group membership
when requested. Only the separate discovery and revisit collections are prepared.
"""
from contextlib import nullcontext
import json
import logging

from yt_playlist.core.activity import WorkBudgetExceeded
from yt_playlist.core.read_memo import preparation_memo
from yt_playlist.repos import home_revisit_progress
from yt_playlist.repos import artist_catalog as artist_identity
from yt_playlist.core.work_diagnostics import maintenance_job
from yt_playlist.rec import (artist_start, choice_evidence, discover, fresh_pool, home_cards, home_vibe,
                             rec_params, surfaces, taste_analysis, transient)

DISCOVERY_SURFACE = "home_discovery"
REVISIT_SURFACE = "home_revisit"
REVISIT_PHASE = 'rec: Home revisit'
MAX_AGE_S = 1800
_LOG = logging.getLogger(__name__)


class _NoJobs:
    def latest(self, kind, parameters):
        return None


ROTATING_CARDS = ("wheelhouse", "explore", "comfort", "fresh", "new_artists", "discover",
                  "rediscover", "into_recently", "cards")
MENU_MAX_AGE_S = 86400


def record_visit(store, now, cards=ROTATING_CARDS):
    """Count an offer and advance rotation for a subsequent visit."""
    store.rec_ledger.record_home_visit(cards, now)


def with_launch_playlist(store, bootstrap, launch_id):
    """Attach a requested playlist's tracks to the radio bootstrap for an in-place launch."""
    if launch_id is None:
        return bootstrap
    source = store.playlists.get_playlist(int(launch_id)) if launch_id.isdecimal() and len(launch_id) < 16 else None
    if source is not None:
        bootstrap["launchPlaylist"] = {"id": source.id, "title": source.title,
            "tracks": [track for track in store.charts.playlist_tracks_detail(source.id)
                       if track.get("available") != 0][:8]}
    return bootstrap


def recap_notice(store, now):
    """Monthly recap ("Your <Month>") nag: once a calendar month is baked into the rollup,
    surface it as a nag card (gated on a completed first sync) linking into the full-screen
    reel. Shown until viewed or dismissed for that month; next month's recap re-shows. Expires
    at the next rollover even if the worker hasn't rebuilt yet, or recent listening is missing.
    """
    from yt_playlist.rec.trend_statistics import last_complete_month
    story = (store.rec_proposals.get_proposals("trend_rollups") or {}).get("story")
    if (story and story.get("month") == last_complete_month(now)
            and store.settings.get_setting("last_sync_at") is not None
            and store.settings.get_setting("recap_viewed_month") != story.get("month")
            and store.settings.get_setting("recap_dismissed_month") != story.get("month")):
        return {"month": story["month"], "month_name": story["month_name"]}
    return None


def card_record_gate(path, *, activity_paused, mixes_ready):
    """Does this request's assembled board get committed into the serving ledger?

    `mixes_ready` is a zero-arg callable, invoked only for "/" once the cheaper
    checks pass, matching the prior short-circuit (it may itself compute and
    cache an access snapshot, which is not needed otherwise).
    """
    if path not in ("/", "/home/cards", "/home/refresh-cards", "/home/vibe"):
        return False
    if activity_paused:
        return False
    if path == "/":
        return mixes_ready()
    return True


def with_starter_fallback(store, result, now):
    """Substitute the artist-choice starter set, in place, when nothing else is ready yet."""
    if result.protos or home_vibe.current(store, now):
        return result
    first = artist_start.first_set(store, now)
    if first:
        result.protos = [first]
        result.slots = [{'proto': first}]
        result.preparing = True
        result.choice_context = {'source': 'explicit_artist_choices',
                                 'artists': first['recipe']['artists']}
    return result


def present_mix_choices(writer, result, payload, now, *, reader=None, logger=None, defer=None):
    """Issue a choice-evidence offer for the currently assembled board, in place."""
    frozen_context = (result.choice_context if result.choice_context is not None
                      else (payload or {}).get('choice_context'))
    if not (result.protos and frozen_context is not None):
        return
    for proto in result.protos:
        if proto.get('experiment'):
            proto['experiment']['ranker_controlled'] = False
    displayed = [slot.get('proto') for slot in result.slots] if result.slots else result.protos
    options = [{"id": p["experiment_id"], "position": position,
                "label": p["label"], "note": p["note"], "intent": p["lane"],
                "genres": list(p.get('genres', [])),
                "assignment": p.get("assignment"),
                **({'group_id': p['group_id']} if p.get('group_id') else {})}
               for position, p in enumerate(displayed, 1) if p]
    try:
        from yt_playlist.rec import recurring_choices
        selection = frozen_context.get('recurring_selection') or {}
        source = writer if reader is None else reader
        captured = selection.get('context') or recurring_choices.local_context(source, frozen_context.get('at', now))
        genres = {genre for option in options for genre in option['genres']}
        axes = source.memoized_read(('recurring-mix-card-genres', tuple(sorted(genres))),
                                   lambda: source.genres.feature_axes(genres)) if genres else {}
        audio = {}
        for option, proto in zip(options, (p for p in displayed if p), strict=True):
            audio[option['id']] = {
                'cues': recurring_choices.mix_cues(option, axes),
                **proto.get('allocation_evidence', {}),
            }
        recurring = recurring_choices.snapshot('mix_card', captured, audio)
        recurring['projection'] = selection.get('projection')
        oid = choice_evidence.present(writer, "mixes", options, now,
            context=frozen_context, window=result.epoch, vibe=result.vibe or None,
            recurring=recurring)
        for proto in result.protos:
            proto["recipe"] = {**proto.get("recipe", {}), "opportunity_id": oid,
                               "option_id": proto["experiment_id"]}
    except Exception:
        if logger is not None:
            logger.warning("Mix choice capture failed", exc_info=True)


def load_discovery(store):
    """The last bounded display pool survives disposable mix/model projections."""
    try:
        payload = store.rec_proposals.get_proposals(DISCOVERY_SURFACE)
        if not isinstance(payload, dict):
            return None
        for field, identity, limit in (('discovery_albums', 'browse_id', 60),
                                       ('discovery_artists', 'artist_id', 40),
                                       ('discovery_tracks', 'key', 40)):
            rows = payload.get(field)
            if not isinstance(rows, list) or len(rows) > limit or any(
                    not isinstance(row, dict) or identity not in row for row in rows):
                return None
            for row in rows:
                value = row[identity]
                if (identity == 'artist_id' and (type(value) is not int or value <= 0)
                        or identity != 'artist_id' and (not isinstance(value, str) or not value)
                        or not isinstance(row.get('artist'), str)
                        or any(row.get(k) is not None and not isinstance(row[k], str)
                               for k in ('genre', 'thumbnail'))):
                    return None
        return payload
    except (ValueError, TypeError):
        return None


def prepare_discovery(store, now):
    """Publish discovery separately, without waiting for complete mix menus."""
    published = False
    try:
        with store.read_snapshot(memo=preparation_memo(store, DISCOVERY_SURFACE)) as snapshot:
            reader = snapshot.store
            previous_display = reader.rec_proposals.display_publication_id(DISCOVERY_SURFACE)
            previous = load_discovery(reader) or {}
            computed = False

            def calculate():
                nonlocal computed
                computed = True
                leans = transient.facet_leans(reader, now)
                tracks = fresh_pool.pick(reader, now, size=40, minimum=1)
                if not (reader.recommendations.available('home') or reader.recommendations.available('fresh')):
                    tracks = previous.get('discovery_tracks', [])
                return {
                    'discovery_albums': discover.pick_discovered_albums(reader, 60, now, facet_leans=leans),
                    'discovery_artists': discover.pick_discovered_artists(reader, 40, now, facet_leans=leans),
                    'discovery_tracks': tracks,
                }

            payload = reader.memoized_read(('discovery', int(now // MAX_AGE_S)), calculate)
            if not computed and previous_display is not None and previous == payload:
                return payload
            encoded = json.dumps(payload, separators=(',', ':'))
            with store.rec_proposals.prepare_home(encoded, now, surface=DISCOVERY_SURFACE) as publication:
                installed = False

                def publish():
                    nonlocal installed
                    if store.rec_proposals.display_publication_id(DISCOVERY_SURFACE) != previous_display:
                        return
                    store.rec_proposals.publish_home(publication, input_revision=snapshot._changes)
                    installed = True

                published = snapshot.publish(publish) and installed
    except WorkBudgetExceeded:
        if not published:
            _LOG.debug('Discovery preparation deferred; keeping the last display pool')
    if published:
        from yt_playlist.library.onboarding_evidence import discovery
        discovery(store, now, payload)
        return payload
    return None


def prepare_revisit(store, now):
    """Checkpoint independent history summaries without spending the mix-menu budget.

    Persist the next component after each completion. A slow component or a
    changing minute cannot make every retry repeat the same completed setup.
    """
    fields = home_revisit_progress.FIELDS
    previous = store.rec_proposals.get_proposals(REVISIT_SURFACE) or {}
    remaining = store.rec_proposals.revisit_remaining()
    if remaining is None:
        remaining = previous.get('remaining')
    remaining = remaining or list(fields)
    targets = (lambda reader: surfaces.rediscover_playlists(reader, now, count=8, pool=8),
               lambda reader: surfaces.rediscover_albums(reader, now, count=9, pool=9),
               lambda reader: surfaces.rediscover_tracks(reader, now))
    deferred_display = None
    deferred_skipped = False

    def _flush_deferred_cursor():
        if not deferred_skipped or not remaining:
            return
        from yt_playlist.core.worker_coordinator import _CURRENT, finalize

        def write_cursor():
            if (store.rec_proposals.display_publication_id(REVISIT_SURFACE) == deferred_display
                    and store.rec_proposals.revisit_remaining() == []):
                store.rec_proposals.save_revisit_remaining(list(remaining))

        if _CURRENT.get() is not None:
            finalize(write_cursor)
        else:
            write_cursor()

    try:
        completed = True
        with maintenance_job(REVISIT_PHASE):
            for field in list(remaining):
                offset = fields.index(field)
                with store.read_snapshot(memo=preparation_memo(store, ('home-revisit', field))) as snapshot:
                    previous_display = snapshot.store.rec_proposals.display_publication_id(REVISIT_SURFACE)
                    previous_remaining = snapshot.store.rec_proposals.revisit_remaining()
                    value = snapshot.store.memoized_read(('home-revisit', field, int(now // MAX_AGE_S)),
                        lambda: targets[offset](snapshot.store))

                    latest = snapshot.store.rec_proposals.get_proposals(REVISIT_SURFACE) or {}
                    next_remaining = [pending for pending in remaining if pending != field]
                    changed = latest.get(field) != value
                    if not changed and previous_display is not None and previous_remaining == []:
                        remaining[:] = next_remaining
                        deferred_display = previous_display
                        deferred_skipped = True
                        continue
                    payload = {key: item for key, item in latest.items() if key != 'remaining'}
                    prepared = (store.rec_proposals.prepare_home(json.dumps({**payload, field: value}), now,
                                surface=REVISIT_SURFACE) if changed else nullcontext(None))
                    with prepared as publication:
                        installed = False

                        def publish():
                            nonlocal installed, deferred_skipped
                            if (store.rec_proposals.display_publication_id(REVISIT_SURFACE) != previous_display
                                    or store.rec_proposals.revisit_remaining() != previous_remaining):
                                return
                            # An unchanged component still advances the durable cursor.
                            if publication is not None:
                                store.rec_proposals.publish_home(publication, input_revision=snapshot._changes)
                            store.rec_proposals.save_revisit_remaining(next_remaining)
                            remaining[:] = next_remaining
                            deferred_skipped = False
                            installed = True

                        if not (snapshot.publish(publish) and installed):
                            completed = False
                            if not installed:
                                store.maintenance_diagnostics.record(
                                    'deferred', reasons=('destination-changed',), phase=REVISIT_PHASE)
                        else:
                            from yt_playlist.library.onboarding_evidence import revisit
                            revisit(store, now, {**payload, field: value})
        if completed:
            store.maintenance_diagnostics.record('completed', phase=REVISIT_PHASE)
    except WorkBudgetExceeded:
        # The failed component has not completed. Persist any skipped unchanged
        # prefix so the next pass resumes here without republishing displays.
        _flush_deferred_cursor()
        store.maintenance_diagnostics.record('deferred', reasons=('time_budget',),
                                             phase=REVISIT_PHASE)
        return False
    except BaseException:
        try:
            _flush_deferred_cursor()
        except Exception:
            pass
        raise
    return completed




def refresh_card_proto(store, payload, now, service, card, calculate):
    """Advance one card's ledger epoch and return its newly chosen proto, if any."""
    cap = max(1, rec_params.get_param(store, "erosion_view_cap"))
    store.rec_ledger.refresh_card(card, cap, now)
    store.rec_ledger.refresh_card("cards", cap, now)
    result = calculate(payload, now)
    return next((p for p in result.protos if p["lane"] == card), None)


def fingerprint(store, payload, now):
    empty = {"breadth": {"families": {}, "breadth": 0}, "eras": [], "transient": {}}
    prepared = (payload or {}).get('fingerprint', empty)
    prepared = {**prepared, 'transient': transient.prepared_facet_leans(store, now)}
    return taste_analysis.taste_fingerprint(store, now, prepared=prepared)


def collections(store, payload, now):
    """Rotate small prepared pools, retaining current source and feedback eligibility."""
    # Each collection has its own worker publication, independent of live mixes.
    return {**revisit(store, now), **discovery(store, payload, now)}


def _attach_revisit_credits(store, playlists):
    artists = getattr(store, 'artists', None)
    batch_credits = getattr(artists, 'video_credits_many', None)
    if not callable(batch_credits) or not playlists:
        return
    videos = [
        track['video_id']
        for playlist in playlists
        for track in playlist.get('tracks', ())
        if track.get('video_id') and track.get('artist_credits') is None
    ]
    if not videos:
        return
    credits_by_video = batch_credits(videos)
    for playlist in playlists:
        for track in playlist.get('tracks', ()):
            vid = track.get('video_id')
            if vid and track.get('artist_credits') is None:
                track['artist_credits'] = credits_by_video.get(vid, [])


def revisit(store, now):
    identities = (('rediscover', 'id'), ('rediscover_albums', 'browse_id'), ('rediscover_tracks', 'key'))
    revisit = store.rec_proposals.get_proposals(REVISIT_SURFACE) or {}
    # Check the publication's own fields before rendering so a damaged
    # collection cannot break the other Home cards.
    payload = _collection_fields(revisit, identities)
    epoch = max(0, store.rec_ledger.card_views('rediscover')-1)
    raw_playlists = payload.get('rediscover', [])
    home_preview_ids = getattr(store.playlists, 'home_preview_ids', None)
    if callable(home_preview_ids):
        existing = home_preview_ids([p['id'] for p in raw_playlists])
        chosen = surfaces.revisit_page([p for p in raw_playlists if p['id'] in existing], 2, epoch, 'playlists')
        playlists = [{**p, **current} for p in chosen if (current := store.playlists.home_preview(p['id']))]
    else:
        all_playlists = [{**p, **current} for p in raw_playlists
                         if (current := store.playlists.home_preview(p['id']))]
        playlists = surfaces.revisit_page(all_playlists, 2, epoch, 'playlists')
    _attach_revisit_credits(store, playlists)
    saved = store.collection.saved_album_ids(browse_ids=[a['browse_id'] for a in payload.get('rediscover_albums', [])])
    recency = store.collection.saved_albums_recency(include_generated=True, browse_ids=saved)
    albums = [a for a in payload.get("rediscover_albums", []) if a["browse_id"] in saved
              and recency.get(a['browse_id']) is not None and recency[a['browse_id']] <= now-30*86400]
    tracks = surfaces.rediscover_tracks(store, now, keys=[t['key'] for t in payload.get('rediscover_tracks', [])])
    return {"rediscover": playlists,
            "rediscover_albums": surfaces.revisit_page(albums, 3, epoch, 'albums'),
            "rediscover_tracks": surfaces.revisit_page(tracks, 15, epoch, 'songs')}


def _collection_fields(payload, identities):
    return {field: rows if isinstance(rows, list) and all(
        isinstance(row, dict) and identity in row for row in rows) else []
        for field, identity in identities if (rows := payload.get(field)) is not None}


def discovery(store, payload, now, *, sections=None):
    wanted = set(sections) if sections is not None else {'albums', 'artists', 'tracks'}
    want_albums = 'albums' in wanted
    want_artists = 'artists' in wanted
    want_tracks = 'tracks' in wanted
    identities = (('discovery_albums', 'browse_id'), ('discovery_artists', 'artist_id'), ('discovery_tracks', 'key'))
    saved_doc = load_discovery(store)
    payload = _collection_fields(saved_doc or {}, identities)
    epoch = home_cards._epoch(store, "discover")
    muted_artists, unresolved_mutes = store.rec_model.artist_mute_targets(now)
    weights = store.rec_model.get_weights(now=now)
    album_pool = payload.get("discovery_albums", []) if want_albums else []
    artist_pool = payload.get("discovery_artists", []) if want_artists else []
    def visible(item):
        family, subgenre = axes.get(item.get('genre'),('',None))
        return (item.get("artist") not in unresolved_mutes and weights.get(f"genre:{family}", 1) != 0
                and weights.get(f"genre:{subgenre}", 1) != 0)
    def artist_visible(item):
        identity = item.get('artist_id')
        return identity is None or (identity not in muted_artists
                                    and artist_identity.token(identity) not in unresolved_mutes)
    album_ids, artist_ids = store.discovery.present_home_tiles(
        [a["browse_id"] for a in album_pool], [a["artist_id"] for a in artist_pool],
        recheck_artist_ownership=want_artists)
    muted_albums = (store.rec_model.muted_album_ids([tile['browse_id'] for tile in album_ids.values()], now)
                    if want_albums and muted_artists else set())
    saved = (store.collection.saved_album_ids(browse_ids=[a['browse_id'] for a in album_pool])
             if want_albums and album_pool else set())
    albums, displayed_releases = [], set()
    for candidate in album_pool:
        browse_id = candidate['browse_id']
        tile = album_ids.get(browse_id)
        if (tile is None or browse_id in saved or tile['browse_id'] in displayed_releases
                or tile['browse_id'] in muted_albums or not artist_visible(tile)):
            continue
        albums.append({**candidate, **tile})
        displayed_releases.add(tile['browse_id'])
    artists = [{**a, **tile} for a in artist_pool
               if (tile := artist_ids.get(a['artist_id'])) is not None and artist_visible(tile)]
    tracks = payload.get("discovery_tracks", []) if want_tracks else []
    # Reuse bounded offer eligibility, allowing discovery grids smaller than a mix.
    if tracks:
        keys = [t["key"] for t in tracks]
        owned = store.rec_query.tracks_by_keys(keys)
        present = store.discovery.playable_discoveries_by_keys(keys)
        blocked = store.rec_model.suppressed_keys("for_you", now, keys=keys)
        track_mutes = store.rec_model.muted_artists(now) if muted_artists else unresolved_mutes
        tracks = [{**t, **{k: present[t["key"]].get(k) for k in
                          ("title", "artist", "video_id", "thumbnail", "genre")}}
                  for t in tracks if t["key"] in present and t["key"] not in owned and t["key"] not in blocked
                  and present[t["key"]].get('artist') not in track_mutes]
    axes = store.genres.feature_axes(item.get('genre') for item in [*albums, *artists, *tracks])
    publication = store.rec_proposals.display_publication_id(DISCOVERY_SURFACE)
    return {"discovery_offer_id": f'home-discover:{publication}' if publication is not None else '',
            "discovery_albums": surfaces.rotate_page([a for a in albums if visible(a)], 15, epoch) if want_albums else [],
            "discovery_artists": surfaces.rotate_page([a for a in artists if visible(a)], 10, epoch) if want_artists else [],
            "discovery_tracks": surfaces.rotate_page([t for t in tracks if visible(t)], 10, epoch) if want_tracks else []}
