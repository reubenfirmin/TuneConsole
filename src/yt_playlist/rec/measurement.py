"""Capture served recommendations and explicit responses without feeding them back as taste.

Only final track recommendations belong here, after assembly/diversity/rotation. Diagnostic previews,
search results and ordinary library tables are not recommendation impressions.
"""
import logging
import uuid

from yt_playlist.core.activity import WorkClosing
from yt_playlist.repos.base import synchronized
from yt_playlist.util.matching import normalize

log = logging.getLogger(__name__)
RETAIN_DAYS = 90


def record_recommendations(store, surface, items, now, *, lane="", mode_id=None,
                           ranker="lane", provenance=None, request_id=None, experiment=None,
                           policy_kind="live", propensity=1.0):
    """Record final order with candidate coverage, ownership and scores."""
    record_offers(store, surface, [{"items": items, "request_id": request_id,
        "lane": lane, "mode_id": mode_id, "ranker": ranker, "provenance": provenance,
        "experiment": experiment, "policy_kind": policy_kind, "propensity": propensity}], now)


def record_offers(store, surface, offers, now):
    """Freeze a response's offered facts on one reader, then journal and close it.

    Keep only JSON facts after capture. Retaining a live reader or Python callback
    until projection would reintroduce the deleted measurement executor/queue.
    """
    if getattr(store, 'activity_paused', False):
        return
    # Instrumentation must never turn a successful recommendation response into an error.
    try:
        offers = [{**row, "items": [dict(it) if isinstance(it, dict) else vars(it).copy()
                                   for it in row["items"]]} for row in offers if row["items"]]
        if not offers:
            return
        from yt_playlist.core.playback_inbox import inbox
        captured = []
        with store.read_view(pinned=True) as reader:
            for offer in offers:
                items = offer.pop('items')
                request_id = offer.pop('request_id', None) or uuid.uuid4().hex
                try:
                    rows = _prepare_impressions(reader, items, now, **offer)
                except WorkClosing:
                    raise
                except Exception:
                    log.warning('recommendation measurement failed for %s offer %s',
                                surface, request_id, exc_info=True)
                    continue
                captured.append({'request_id': request_id, 'rows': rows})
        if captured:
            inbox(store).record('served', {'surface': surface, 'offers': captured}, now)
    except WorkClosing:
        raise
    except Exception:
        log.warning("recommendation measurement failed for %s", surface, exc_info=True)


def _prepare_impressions(store, items, now, *, lane="", mode_id=None, ranker="lane", provenance=None,
                         experiment=None, policy_kind="live", propensity=1.0):
    """Resolve offered candidate facts from the captured snapshot."""
    keys = [it.get("key") or it.get("identity_key") for it in items]
    offered = [key for key in keys if key]
    meta = store.rec_query.tracks_by_keys(offered)
    discovered = store.discovery.discovered_tracks_by_keys(offered)
    content = store.rec_query.content_inputs_by_keys(offered)
    last_plays = store.history.last_plays_for(offered)
    resolved = [{**(meta.get(key) or {}), **(discovered.get(key) or {}), **item}
                for key, item in zip(keys, items)]
    genre_axes = store.genres.feature_axes(
        details.get('genre') or content.get(key, {}).get('genre') for key, details in zip(keys, resolved) if key)
    rows = impression_facts(items, keys, resolved, content, discovered, last_plays, genre_axes,
        audio_cols=store.rec_query.AUDIO_COLS, lane=lane, mode_id=mode_id,
        ranker=ranker, provenance=provenance, policy_kind=policy_kind, propensity=propensity, experiment=experiment)
    return rows


def impression_facts(items, keys, resolved, content, discovered, last_plays, genre_axes, *,
                     audio_cols, lane, mode_id, ranker, provenance, policy_kind, propensity, experiment):
    """Describe only the offered candidates, from coherent captured metadata."""
    rows = []
    for rank, (key, item, details) in enumerate(zip(keys, items, resolved), 1):
        if not key:
            continue
        inputs = content.get(key, {})
        genre = details.get("genre") or inputs.get("genre")
        year = details.get("year") or inputs.get("year")
        candidate = {
            "artist": normalize(details.get("artist") or ""),
            "genre": genre_axes[genre][0] if genre else None,
            "coverage": {"genre": bool(genre), "year": bool(year),
                         "audio": bool(details.get("audio") or inputs.get("audio") or
                                       any(details.get(c) not in (None, "") for c in audio_cols))},
            "ownership": "owned" if key in content else "cold" if key in discovered or
                         item.get("out_of_corpus") else "unknown",
            "last_played": last_plays.get(key), "video_id": details.get("video_id"),
        }
        serving_context = {k: v for k, v in (item.get("serving_context") or {}).items()
                           if k != 'intensity_ensemble'}
        rows.append({"identity_key": key, "rank": item.get("rank", rank),
                     "lane": item.get("lane") or lane, "mode_id": item.get("mode_id", mode_id),
                     "score": item.get("score"),
                     "provenance": {"ranker": ranker, **(provenance or {}),
                                    **serving_context, "candidate": candidate,
                                    "policy_kind": policy_kind, "propensity": propensity,
                                    "experiment": experiment,
                                    "score_available": item.get("score") is not None}})
    return rows


def maintain_storage(store, now, *, progress=False):
    """Keep served impression and response retention bounded."""
    pending = bool(store.rec_ledger.maintain_impressions(now))
    store.rec_ledger.maintain_responses(now)
    if progress:
        return {'published': True, 'pending': pending}
    return True


def record_action(store, kind, now, *, keys=(), video_id=None, playlist_id=None,
                  event_id=None, generated=False, prune=True):
    from yt_playlist.core.playback_inbox import inbox
    return inbox(store).record('action', {'kind': kind, 'keys': list(keys), 'video_id': video_id,
        'playlist_id': playlist_id, 'event_id': event_id or uuid.uuid4().hex,
        'generated': generated, 'prune': prune}, now)


@synchronized
def project_action(store, kind, now, *, keys=(), video_id=None, playlist_id=None,
                   event_id=None, generated=False, prune=True):
    """Log a successful explicit action separately from observed plays and organic taste evidence."""
    if getattr(store, 'activity_paused', False):
        return
    keys = set(keys)
    if video_id:
        key = store.tracks.library_identity_key_for_video(video_id)
        if key:
            keys.add(key)
        else:
            keys.update(store.discovery.identity_keys_for_video(video_id))
    if playlist_id is not None:
        keys.update(store.playlists.get_playlist_track_keys(playlist_id))
    options = {} if prune else {'prune': False}
    return store.rec_ledger.record_recommendation_outcomes(event_id or uuid.uuid4().hex, kind, keys, now,
                                                         generated=generated, **options)
