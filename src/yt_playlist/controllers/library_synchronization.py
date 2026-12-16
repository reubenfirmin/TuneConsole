"""Incremental account synchronization over explicit repository and command ports."""
import logging
import json
from yt_playlist.integrations.authentication import is_auth_error as _is_auth_error
from yt_playlist.core.bridge import BridgeError
from yt_playlist.core.activity import WorkClosing, check_stopping
from yt_playlist.core.playback_inbox import PlaybackFeedbackPending
from yt_playlist.util.matching import identity_key, track_artist
from yt_playlist.util.action_kinds import SAVE_SONG
from yt_playlist.util.music_catalog import release_year, song, source_fields
from yt_playlist.util.retry import error_summary, with_retry
from yt_playlist.util.thumbnails import best_thumb
from yt_playlist.integrations.youtube_music_errors import PlaylistBrowseShell, PlaylistSnapshot
from yt_playlist.library.playlist_metadata import is_generated_description
from yt_playlist.controllers.youtube.playlist_snapshot import is_complete_playlist, validate_playlist
from yt_playlist.library.sync_outcomes import (combined_status,
                                               resource, retained, Schedule)
from yt_playlist.repos.base import GENERATED_GROUP

logger = logging.getLogger(__name__)

_artist = track_artist


def _upsert_tracks_batch(store, items):
    batch_fn = getattr(store.tracks, 'upsert_tracks_batch', None)
    if callable(batch_fn):
        return batch_fn(items)
    return [store.tracks.upsert_track(**item) for item in items]


def _observe_tracks_batch(store, items):
    batch_fn = getattr(store.tracks, 'observe_tracks_batch', None)
    if callable(batch_fn):
        return batch_fn(items)
    return [store.tracks.observe_track(**item) for item in items]


def _drain(steps):
    while True:
        try:
            next(steps)
        except StopIteration as finished:
            return finished.value


class LibrarySynchronization:
    def __init__(self, *, accounts, collection, history, playlists, settings, tracks, sync, actions,
                 reconcile_ratings, record_ratings, retry_insertions, remember_album):
        self.accounts, self.collection, self.history = accounts, collection, history
        self.playlists, self.settings, self.tracks, self.sync = playlists, settings, tracks, sync
        self.actions = actions
        self.reconcile_ratings, self.record_ratings = reconcile_ratings, record_ratings
        self.retry_insertions, self.remember_album = retry_insertions, remember_album

    def run(self, clients, now, **options):
        return sync_all(self, clients, now, **options)

    def steps(self, clients, now, **options):
        if sync_all is _sync_all:
            return sync_steps(self, clients, now, **options)
        return sync_all(self, clients, now, **options)

    def identity(self, account_id, client, now, **options):
        return sync_identity(self, account_id, client, now, **options)

    def refresh(self, account_id, client, provider_playlist_id, title, now, **options):
        return refresh_playlist(self, account_id, client, provider_playlist_id, title, now, **options)

    def saved_albums(self, clients, progress, **options):
        return _sync_saved_albums(self, clients, progress, **options)

    def album_tracks(self, clients, saved, progress):
        return _materialize_album_tracks(self, clients, saved, progress)

# Within one sync run, a track's rated-map status is the HIGHEST-priority status seen across every
# playlist it appears in. YTM's likeStatus is per-context: a liked track that also sits in ordinary
# playlists reads INDIFFERENT there (the rating simply is not populated in that context), so
# last-writer-wins would flap the same track LIKE/INDIFFERENT run to run depending on fetch order,
# deleting and re-recording the like each day. LIKE must beat INDIFFERENT; only DISLIKE beats LIKE.
# Only a COMPLETE run of INDIFFERENT observations can establish a genuine un-like.
_STATUS_PRIORITY = {"INDIFFERENT": 0, "LIKE": 1, "DISLIKE": 2}


def _complete_rating_context(detail):
    """Missing pages or unpopulated ratings leave this playlist's evidence unknown."""
    return (is_complete_playlist(detail)
            and all(t.get("likeStatus") in _STATUS_PRIORITY for t in detail["tracks"]))


def _sync_generated_group(store, ytm, description, groups, account_id=None):
    """Reconcile explicit remote policy while preserving the user's display group."""
    ytm = store.playlists.playlist_reference(ytm,account_id)
    store.playlists.reconcile_playlist_provenance(ytm, description)
    marked = is_generated_description(description)
    current = groups.get(ytm)
    if marked and current is None:
        store.playlists.set_playlist_group(ytm, GENERATED_GROUP)
    elif (not store.playlists.is_quarantined_playlist(ytm)) and current == GENERATED_GROUP:
        store.playlists.set_playlist_group(ytm, "")


def _emit(on_progress, type, text, **extra):
    """Report a progress event to an optional callback (used to stream sync to the browser)."""
    check_stopping()
    if on_progress is not None:
        on_progress({"type": type, "text": text, **extra})

def _first_playlist_order(playlist):
    """Get a small playable seed before large lists, empty lists, and Liked Music."""
    if playlist["playlistId"] in ("LM", "VLLM"):
        return (3, 0)
    count = playlist.get("count")
    if isinstance(count, str) and count.isdecimal():
        count = int(count)
    if type(count) is int and count > 0:
        return (0, count)
    return (2, 0) if count == 0 else (1, 0)

def sync_identity_steps(store, account_id, client, now, on_progress=None, label=None,
                        on_auth_expired=None, on_auth_ok=None, *, schedule=None, checkpoint=None):
    schedule = schedule or Schedule(store.sync.state(), now)
    label = label or f"identity {account_id}"
    try:
        resources, auth_bad = yield from _sync_playlists_steps(store, account_id, client, now, on_progress,
                                                               label, on_auth_expired, schedule, checkpoint)
    except WorkClosing:
        raise
    except Exception as exc:
        detail = error_summary(exc)
        resources = {name: resource("failed", "Playlist library unavailable.")
                     for name in ("playlist_listing", "playlists", "ratings")}
        resources["playlists"]["items"] = {pid: retained(item) for pid, item in
            schedule.previous(account_id, "playlists").get("items", {}).items()}
        auth_bad = _is_auth_error(exc)
        logger.warning("playlist-library fetch failed for identity %s: %s", account_id, detail, exc_info=True)
        _emit(on_progress, "err", f"{label}: playlist library unavailable.")
    if checkpoint:
        checkpoint(resources)
    yield
    if schedule.resource_due(account_id, "history"):
        resources["history"], history_auth_bad = _sync_history(
            store, account_id, client, now, on_progress, label, on_auth_expired)
        auth_bad = auth_bad or history_auth_bad
        if checkpoint:
            checkpoint(resources)
        yield
    else:
        resources["history"] = retained(schedule.previous(account_id, "history"))
        if checkpoint:
            checkpoint(resources)
    if schedule.resource_due(account_id, 'saved_songs'):
        resources['saved_songs'], songs_auth_bad = _sync_saved_songs(store, account_id, client, now, on_progress)
        auth_bad = auth_bad or songs_auth_bad
        if checkpoint:
            checkpoint(resources)
        yield
    else:
        resources['saved_songs'] = retained(schedule.previous(account_id, 'saved_songs'))
        if checkpoint:
            checkpoint(resources)
    if not auth_bad:
        store.reconcile_ratings(account_id, client)
        if on_auth_ok and any(r.get("status") == "complete" and not r.get("_retained")
                              for r in resources.values()):
            on_auth_ok(account_id)
    status = combined_status(resources.values())
    playlists = resources["playlists"]
    _emit(on_progress, "info", f"{label}: {status} ({playlists.get('refreshed', 0)} playlists refreshed, "
          f"{playlists.get('skipped', 0)} skipped)")
    return {"label": label, "resources": resources, "status": status}


def sync_identity(store, account_id, client, now, on_progress=None, label=None,
                  on_auth_expired=None, on_auth_ok=None, *, schedule=None, checkpoint=None):
    return _drain(sync_identity_steps(store, account_id, client, now, on_progress=on_progress,
        label=label, on_auth_expired=on_auth_expired, on_auth_ok=on_auth_ok,
        schedule=schedule, checkpoint=checkpoint))


def _newer_song_removals(actions, account_id, baseline):
    """Only a confirmed local decision can overrule a snapshot in flight."""
    decisions = {}
    for action_id, status in actions.versions(SAVE_SONG).items():
        if status != 'executed' or baseline.get(action_id) == 'executed':
            continue
        params = json.loads(actions.get_action(action_id).params_json)
        if params['account_id'] == account_id:
            decisions.setdefault(params['song']['video_id'], params.get('saved', True))
    return {video for video, saved in decisions.items() if not saved}


def _sync_saved_songs(store, account_id, client, now, on_progress=None):
    """Import native song-library ownership; ratings still come from their own evidence.

    This is additive, like playlist acquisition. A missing or incomplete native
    snapshot cannot erase songs acquired through likes, playlists or a live save.
    """
    try:
        baseline = store.actions.versions(SAVE_SONG)
        rows = client.get_library_songs(limit=None)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError('Incomplete saved-song snapshot')
        _emit(on_progress, 'info', 'Reading your saved songs', stage='songs', i=1 if rows else 0,
              total=len(rows), completed=0)
        with store.actions.guard():
            removed = _newer_song_removals(store.actions, account_id, baseline)
        imported = set()
        try:
            for start in range(0, len(rows), 25):
                check_stopping()
                chunk = rows[start:start + 25]
                prepared = []
                for raw in chunk:
                    check_stopping()
                    item = song(raw)
                    if item is None:
                        if raw.get('isAvailable') is False:
                            continue
                        raise ValueError('Saved-song snapshot lacks track identity')
                    if item['video_id'] in removed:
                        continue
                    values = {key: value for key, value in item.items() if key not in ('duration', 'available')}
                    prepared.append((item['video_id'], values))
                if prepared:
                    _upsert_tracks_batch(
                        store,
                        [{**values, 'available': True, 'created_at': now} for _, values in prepared],
                    )
                    imported.update(video_id for video_id, _ in prepared)
                completed = min(start + len(chunk), len(rows))
                _emit(on_progress, 'step', f'Reading song {completed} of {len(rows)}', stage='songs',
                      i=completed, total=len(rows), completed=completed)
        finally:
            # Import can also overlap a later removal. Reconcile its confirmed
            # decision without holding a database lock over the full import.
            with store.actions.guard():
                removed = _newer_song_removals(store.actions, account_id, baseline) & imported
                for video in removed:
                    store.tracks.remove_song_library_membership(video)
        return resource('complete', refreshed=len(imported - removed)), False
    except WorkClosing:
        raise
    except Exception as exc:
        logger.warning('native saved-song import unavailable for account %s', account_id, exc_info=True)
        return resource('failed', 'Saved songs unavailable.'), _is_auth_error(exc)


def _sync_playlists_steps(store, account_id, client, now, on_progress, label, on_auth_expired, schedule, checkpoint=None):
    label = label or f"identity {account_id}"
    resources = {}
    auth_bad = False

    def result():
        return resources, auth_bad

    def unavailable(status, message):
        resources.update({name: resource(status, message)
                          for name in ("playlist_listing", "playlists", "ratings")})
        resources["playlists"]["items"] = {pid: retained(item) for pid, item in
            schedule.previous(account_id, "playlists").get("items", {}).items()}
        return result()
    if (not schedule.resource_due(account_id, "playlist_listing") and
            schedule.previous(account_id, "playlist_listing").get("status") != "complete"):
        return {name: retained(schedule.previous(account_id, name))
                for name in ("playlist_listing", "playlists", "ratings")}, False
    logger.info("syncing identity %s", account_id)
    # Only these rows can be disproved by this library snapshot. A playlist created while
    # the remote fetch is in flight may not appear in it yet, even while it is playing.
    expected_revisions = store.playlists.playlist_revisions(account_id)
    existing_playlists = [p for p in store.playlists.get_playlists() if p.account_id == account_id]
    existing_by_remote = {p.provider_playlist_id: p for p in existing_playlists}
    _emit(on_progress, "info", f"{label}: fetching playlists…", stage="playlists")
    try:
        if schedule.resource_due(account_id, "playlist_listing"):
            playlists = with_retry(lambda: client.get_library_playlists(limit=None),
                                   operation=f"fetch library for {label!r} (identity {account_id})",
                                   check_cancelled=check_stopping)
            resources["playlist_listing"] = resource("complete", entries=playlists)
            resources["playlist_listing"]["verified_empty"] = (not playlists and
                                                                  getattr(playlists, "complete", False))
        else:
            resources["playlist_listing"] = retained(schedule.previous(account_id, "playlist_listing"))
            playlists = resources["playlist_listing"].get("entries", [])
        if (not isinstance(playlists, list)
                or any(not isinstance(p, dict) or not p.get("playlistId") for p in playlists)):
            raise ValueError("playlist snapshot is unavailable")
    except WorkClosing:
        raise
    except BridgeError as e:
        # The extension is disconnected / no signed-in tab / a bridge timeout: a CONNECTION problem,
        # not a dead session. Skip this identity quietly, do NOT flag re-auth, do NOT raise. The
        # background sync daemon retries once the extension reconnects.
        logger.info("identity %s: extension not connected, skipping (%s)", account_id, e)
        _emit(on_progress, "info", f"{label}: extension not connected, skipping")
        return unavailable("skipped", "Extension not connected")
    except Exception as e:  # noqa: BLE001 - an expired session shouldn't abort the whole sync
        if _is_auth_error(e):
            auth_bad = True
            logger.warning("auth expired for identity %s: %s", account_id, e)
            if on_auth_expired:
                on_auth_expired(account_id, label)
            _emit(on_progress, "auth_expired",
                  f"{label}: YouTube session expired. Re-authenticate", label=label)
            return unavailable("failed", "YouTube session expired")
        raise
    _emit(on_progress, "info", f"{label}: {len(playlists)} playlists", count=len(playlists))
    total = len(playlists)
    seen_ytm = set()
    groups = store.playlists.get_playlist_groups()        # for the generated-quarantine reconciliation below
    rated: dict[str, str] = {}                  # videoId -> likeStatus; see _STATUS_PRIORITY
    saved_ratings: dict[str, str] = {}
    ratings_complete = True
    positive_ratings_saved = False
    refreshed = skipped = incomplete = reused = 0
    previous_items = schedule.previous(account_id, "playlists").get("items", {})
    previous_listing = schedule.previous(account_id, "playlist_listing")
    # Periodic full reads also reconcile neutral ratings. Retries between those
    # sweeps reuse healthy membership without claiming fresh neutral evidence.
    full_refresh = (previous_listing.get("status") == "complete" and
                    schedule.resource_due(account_id, "playlist_listing"))
    first_load = (not schedule.state and not existing_playlists
                  and store.settings.get_setting("last_sync_at") is None)
    # Retain the first acquisition order too, so restart continues at its next
    # position rather than numbering a different ordering from the beginning.
    fetch_order = sorted(playlists, key=_first_playlist_order) if first_load else playlists
    if first_load:
        resources['playlist_listing']['entries'] = fetch_order
    # A checkpoint can itself be interrupted. Keep prior active items in the
    # initial resume checkpoint, before the loop has visited them again.
    items = {pl['playlistId']: retained(previous_items[pl['playlistId']])
             for pl in fetch_order if pl['playlistId'] in previous_items}
    resources['playlists'] = resource('partial', 'Import in progress', items=items)
    resources['ratings'] = resource('skipped', 'Waiting for complete playlist evidence')
    dropped_deleted = set()
    verified_listing = [None]

    def _known_deleted(pid):
        actions = getattr(store, 'actions', None)
        has_deletion = getattr(actions, 'has_completed_deletion', None)
        return existing_by_remote.get(pid) is None and callable(has_deletion) and has_deletion(account_id, pid)

    def _absent_from_certified_listing(pid):
        if verified_listing[0] is None:
            try:
                fresh = client.get_library_playlists(limit=None)
                if isinstance(fresh, PlaylistSnapshot) and all(
                        isinstance(row, dict) and isinstance(row.get('playlistId'), str) for row in fresh):
                    verified_listing[0] = {row['playlistId'].removeprefix('VL') for row in fresh}
                else:
                    verified_listing[0] = False
            except Exception:
                verified_listing[0] = False
        return isinstance(verified_listing[0], set) and pid.removeprefix('VL') not in verified_listing[0]

    if checkpoint:
        checkpoint(resources)
    for i, pl in enumerate(fetch_order, 1):
        check_stopping()
        pid = pl["playlistId"]
        if store.actions.get_pending_deletion(account_id, pid) is not None:
            continue
        context = f"playlist {pl.get('title', '')!r} ({pid}), account {label!r} (identity {account_id})"
        seen_ytm.add(pid)  # mark seen before fetch so a transient read failure doesn't prune it
        previous = previous_items.get(pid, {})
        if not full_refresh and not schedule.due(previous):
            items[pid] = retained(previous)
            reused += 1
            # An older snapshot cannot prove that a rating became neutral today.
            ratings_complete = False
            continue
        _emit(on_progress, "info", f"Reading playlist {i} of {total}: {pl.get('title', '')}", i=i, total=total, stage="playlists")
        ref = store.playlists.playlist_reference(pid, account_id)
        expected_revision = expected_revisions.get(ref, 0)
        known_deleted = _known_deleted(pid)
        try:
            detail = with_retry(lambda: client.get_playlist(pid, limit=None), operation=f"fetch {context}",
                                attempts=1 if (first_load or known_deleted) else 3, check_cancelled=check_stopping)
            if (not isinstance(detail, dict) or not isinstance(detail.get("tracks"), list)
                    or any(not isinstance(t, dict) for t in detail["tracks"])
                    or detail.get("error")
                    or ("status" in detail and detail["status"] != "STATUS_SUCCEEDED")):
                raise ValueError("playlist tracks unavailable")
        except WorkClosing:
            raise
        except PlaylistBrowseShell as e:
            if known_deleted or _absent_from_certified_listing(pid):
                dropped_deleted.add(pid)
                seen_ytm.discard(pid)
                items.pop(pid, None)
                listing_entries = resources.get("playlist_listing", {}).get("entries")
                if isinstance(listing_entries, list):
                    resources["playlist_listing"]["entries"] = [
                        entry for entry in listing_entries if entry.get("playlistId") != pid
                    ]
                logger.info("dropping deleted %s after PlaylistBrowseShell", context)
                if checkpoint:
                    checkpoint(resources)
                yield
                continue
            skipped += 1
            ratings_complete = False
            logger.warning("skipping %s: %s; keeping any cached playlist/tracks. "
                           "Check https://music.youtube.com/playlist?list=%s with this account; "
                           "full exception at DEBUG", context, error_summary(e), pid)
            _emit(on_progress, "info", f"{label} › skipped {pl.get('title', '')} (couldn't read)",
                  i=i, total=total, stage='playlists', completed=i)
            items[pid] = resource("failed", "Could not read playlist.")
            if checkpoint:
                checkpoint(resources)
            yield
            continue
        except Exception as e:  # noqa: BLE001 - one bad/just-deleted playlist must not abort the sync
            skipped += 1
            ratings_complete = False
            if _is_auth_error(e):
                auth_bad = True
                if on_auth_expired:
                    on_auth_expired(account_id, label)
            logger.warning("skipping %s: %s; keeping any cached playlist/tracks. "
                           "Check https://music.youtube.com/playlist?list=%s with this account; "
                           "full exception at DEBUG", context, error_summary(e), pid)
            _emit(on_progress, "info", f"{label} › skipped {pl.get('title', '')} (couldn't read)",
                  i=i, total=total, stage='playlists', completed=i)
            items[pid] = resource("failed", "Could not read playlist.")
            if checkpoint:
                checkpoint(resources)
            yield
            continue
        ratings_complete = ratings_complete and _complete_rating_context(detail)
        complete = is_complete_playlist(detail)
        if not complete:
            incomplete += 1
            count = detail.get("trackCount")
            advertised = count if type(count) is int else "missing" if count is None else "invalid"
            reason = (f"advertised={advertised}, received={len(detail['tracks'])}, "
                      f"continuation={bool(detail.get('continuation') or detail.get('continuations'))}")
            audit = detail.get('_readAudit')
            if isinstance(audit, dict):
                reason += ', ' + ', '.join(f'{field}={audit.get(field)}' for field in
                    ('pages', 'raw_items', 'omitted', 'unidentified', 'exhausted'))
            items[pid] = resource("partial", reason)
        track_ids = []
        detail_tracks = detail.get("tracks", [])
        for start in range(0, len(detail_tracks), 50):
            if start > 0:
                check_stopping()
            chunk = detail_tracks[start:start + 50]
            if complete:
                batch_items = [
                    {
                        'video_id': t.get("videoId"),
                        'title': t.get("title", ""),
                        'artist': t.get('artist') or _artist(t),
                        **source_fields(t),
                        'thumbnail': t.get('thumbnail') or best_thumb(t.get("thumbnails")),
                        'library': False,
                    }
                    for t in chunk
                ]
                track_ids.extend(_upsert_tracks_batch(store, batch_items))
            else:
                # Retain positive catalog/rating evidence without turning a page
                # into library membership, including for a newly discovered list.
                batch_items = [
                    {
                        'video_id': t.get("videoId"),
                        'title': t.get("title", ""),
                        'artist': t.get('artist') or _artist(t),
                        'created_at': now,
                        **source_fields(t),
                        'thumbnail': t.get('thumbnail') or best_thumb(t.get("thumbnails")),
                        'library': False,
                    }
                    for t in chunk
                ]
                _upsert_tracks_batch(store, batch_items)
            for t in chunk:
                status = t.get("likeStatus")
                if status in _STATUS_PRIORITY and t.get("videoId"):
                    rk = t["videoId"]
                    if rk not in rated or _STATUS_PRIORITY[status] > _STATUS_PRIORITY[rated[rk]]:
                        rated[rk] = status
        # Positive evidence is safe before the whole listing completes. Persist
        # it before checkpointing membership so restart cannot lose these likes.
        positive = {
            vid: rated[vid]
            for t in detail['tracks']
            if (vid := t.get('videoId')) in rated
            and rated[vid] != 'INDIFFERENT'
            and saved_ratings.get(vid) != rated[vid]
        }
        if positive:
            try:
                store.record_ratings(account_id, positive, source='sync', now=now)
                saved_ratings.update(positive)
                positive_ratings_saved = True
            except PlaybackFeedbackPending:
                logger.info("identity %s: deferring per-playlist sync ratings while playback feedback replays",
                            account_id)
        if not complete:
            _sync_generated_group(store, pid, detail.get("description"), groups, account_id)
            logger.warning("incomplete %s (%s); keeping any cached playlist/tracks until a complete read",
                           context, reason)
            _emit(on_progress, "info", f"{label} › {pl.get('title', '')} (incomplete; waiting for a complete read)",
                  i=i, total=total, stage='playlists', completed=i)
            if checkpoint:
                checkpoint(resources)
            yield
            continue
        cached = existing_by_remote.get(pid)
        retained_listing = resources['playlist_listing'].get('_retained')
        title = detail.get('title') or (cached.title if retained_listing and cached else pl.get('title', ''))
        thumbnail = best_thumb(detail.get('thumbnails')) or (None if retained_listing else best_thumb(pl.get('thumbnails')))
        db_pid = store.playlists.publish_playlist_snapshot(
            account_id, pid, title, track_ids, now,
            expected_revision=expected_revision,
            thumbnail=thumbnail,
            remote_items=[{'video_id': track['videoId'], 'handle': track.get('setVideoId')}
                          for track in detail['tracks']])
        if db_pid is None:
            skipped += 1
            ratings_complete = False
            items[pid] = resource("partial", "Playlist changed locally during the read; retry required")
            _emit(on_progress, "info", f"{label} › {pl.get('title', '')} (newer local edit kept; will retry)",
                  i=i, total=total, stage="playlists", completed=i)
            if checkpoint:
                checkpoint(resources)
            yield
            continue
        track_ids = list(dict.fromkeys(track_ids))
        store.retry_insertions(db_pid, client, now, attempts=1)
        store.playlists.ensure_playlist_thumbnail(db_pid)
        _sync_generated_group(store, pid, detail.get("description"), groups,account_id)
        refreshed += 1
        items[pid] = resource("complete")
        _emit(on_progress, "step", f"{label} › {pl.get('title', '')} ({len(track_ids)} tracks)",
              i=i, total=total, stage="playlists", completed=i)
        if checkpoint:
            checkpoint(resources)
        yield

    # Prune playlists no longer in this identity's remote library (deleted elsewhere / stale rows),
    # but ONLY when the fetch actually returned a library. An empty result is almost always a
    # transient or session glitch (it doesn't always surface as a 401/403), and pruning on it would
    # destructively wipe every playlist for the identity. Sync must only *update* on success, never
    # clear on a non-result. A later, real sync re-adds anything genuinely missing.
    verified_empty = not playlists and resources["playlist_listing"].get("verified_empty", False)
    if (playlists or verified_empty) and not resources["playlist_listing"].get("_retained"):
        stale = [p for p in existing_playlists if p.provider_playlist_id not in seen_ytm]
        removed = 0
        for p in stale:
            if p.provider_playlist_id not in ('LM', 'SE'):
                # The local playlist survives a missing provider listing. Mirror
                # reconciliation decides whether the link is gone or uncertain.
                continue
            ref = store.playlists.playlist_reference(p.provider_playlist_id, account_id)
            if store.playlists.remove_playlist(p.id, expected_revision=expected_revisions.get(ref, 0)):
                removed += 1
            else:
                items[p.provider_playlist_id] = resource("partial", "Playlist changed locally during listing; retry required")
                # Absence came from this listing, not an individual playlist
                # read. Retry the listing itself so a retained snapshot cannot
                # silently discard this unresolved child on the next attempt.
                resources["playlist_listing"].update(
                    status="partial", message="Playlist changed locally during listing; retry required")
                ratings_complete = False
        if removed:
            _emit(on_progress, "info", f"{label}: removed {removed} playlist(s) no longer present")
    elif not playlists and not verified_empty:
        # An empty library on a configured identity is, in practice, a broken/expired session. Some
        # endpoints return [] instead of raising a 401 (exactly what happened to the master account
        # while the brand account got a clean 401). Treat it the SAME: flag for re-auth, never prune.
        auth_bad = True
        logger.warning("identity %s returned no playlists, flagging for re-auth, keeping existing",
                       account_id)
        if on_auth_expired:
            on_auth_expired(account_id, label)
        _emit(on_progress, "auth_expired",
              f"{label}: returned no playlists. Session may have expired, re-authenticate", label=label)
        resources["playlist_listing"] = resource("failed", "Unverified empty playlist snapshot")
        # This response disproves no membership. Preserve the same active
        # children as other unavailable-listing paths, including their clocks.
        items = {pid: retained(item) for pid, item in previous_items.items()}

    incomplete_summary = f", {incomplete} incomplete" if incomplete else ""
    playlist_summary = f"{refreshed} refreshed, {skipped} skipped{incomplete_summary}, {reused} reused"
    item_status = combined_status(items.values()) if items else "complete"
    resources["playlists"] = resource(
        "failed" if auth_bad else item_status,
        "No playlist snapshot" if auth_bad else playlist_summary,
        refreshed=refreshed, skipped=skipped, incomplete=incomplete, reused=reused, items=items)
    if not dropped_deleted and reused == len(playlists) and resources["playlist_listing"].get("_retained"):
        resources["playlists"]["_retained"] = True
    rating_status = ("complete" if ratings_complete and not auth_bad else
                     "partial" if any(s != "INDIFFERENT" for s in rated.values()) else "skipped")
    resources["ratings"] = resource(rating_status,
                                    "" if ratings_complete and not auth_bad else
                                    "Incomplete playlist evidence; neutral ratings preserved")
    if reused and schedule.previous(account_id, "ratings"):
        resources["ratings"] = retained(schedule.previous(account_id, "ratings"))

    # An unread context might contain the LIKE/DISLIKE hidden by an ordinary playlist's
    # INDIFFERENT. Apply the same trustworthy evidence to account ratings and model feedback.
    if not ratings_complete:
        rated = {video_id: status for video_id, status in rated.items() if status != "INDIFFERENT"}
    remaining_ratings = {
        video_id: status for video_id, status in rated.items()
        if saved_ratings.get(video_id) != status
    }
    if remaining_ratings or (not saved_ratings and not rated):
        try:
            store.record_ratings(account_id, remaining_ratings, source="sync", now=now)
        except PlaybackFeedbackPending:
            logger.info("identity %s: deferring sync ratings while playback feedback replays", account_id)
            resources["ratings"] = resource(
                "partial" if positive_ratings_saved else "skipped",
                "Waiting for local playback feedback replay",
            )
    logger.info("synced identity %s (%s): %d playlists listed, %d refreshed, %d skipped, %d incomplete, %d reused",
                account_id, label, len(playlists), refreshed, skipped, incomplete, reused)
    return result()


def _sync_playlists(store, account_id, client, now, on_progress, label, on_auth_expired, schedule, checkpoint=None):
    return _drain(_sync_playlists_steps(store, account_id, client, now, on_progress,
                                        label, on_auth_expired, schedule, checkpoint))


def _sync_history(store, account_id, client, now, on_progress, label, on_auth_expired):
    _emit(on_progress, "info", f"{label}: fetching history…", stage="history")
    try:  # history is best-effort (powers stale detection); never let it fail the whole sync
        history = with_retry(lambda: client.get_history(),
                             operation=f"fetch history for {label!r} (identity {account_id})",
                             check_cancelled=check_stopping)
        if not isinstance(history, list) or any(not isinstance(t, dict) for t in history):
            raise ValueError("history snapshot is unavailable")
        hist = []
        for start in range(0, len(history), 50):
            check_stopping()
            chunk = history[start:start + 50]
            with_vid = [
                (
                    idx,
                    {
                        'video_id': t["videoId"],
                        'title': t.get("title", ""),
                        'artist': _artist(t),
                        'now': now,
                        'year': t.get('year'),
                        'year_source': 'get_history.year',
                        'album_browse_id': source_fields(t)['album_browse_id'],
                    },
                )
                for idx, t in enumerate(chunk)
                if t.get("videoId")
            ]
            observed_keys = (
                dict(zip((idx for idx, _ in with_vid), _observe_tracks_batch(store, [item for _, item in with_vid])))
                if with_vid else {}
            )
            for idx, t in enumerate(chunk):
                if idx in observed_keys:
                    key = observed_keys[idx]
                else:
                    raw_key = identity_key(t.get("title", ""), _artist(t))
                    key = store.tracks.resolve_identity_key(raw_key) or raw_key
                hist.append((key, t.get("played")))
        # Record plays keyed by (track, played-date): YouTube re-sends the same recently-played window
        # each fetch (~91% overlap), so record_history_plays dedups on the absolute play-date (the
        # relative `played` bucket resolved via `now`). #75: this daily fetch is now BACKFILL for plays
        # that happened while the app was not running; live plays arrive via the extension's play
        # events (library/live_plays.py) and dedup against the same (track, date) model.
        store.history.record_history_plays(account_id, now, hist,
                                   source_timezone=getattr(client, "history_timezone", None))
        return resource("complete", refreshed=len(hist)), False
    except WorkClosing:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("history fetch failed for identity %s: %s", account_id, error_summary(e), exc_info=True)
        _emit(on_progress, "info", f"{label}: history unavailable (skipped)")
        auth_bad = _is_auth_error(e)
        if auth_bad:
            if on_auth_expired:
                on_auth_expired(account_id, label)
        return resource("failed", "History unavailable."), auth_bad

def refresh_playlist(store, account_id, client, provider_playlist_id, title, now, *, snapshot=None,
                     expected_revision=None, created_at=None) -> None:
    """Re-fetch a single playlist's tracks into the store, fast post-merge refresh (no full sync)."""
    if snapshot is None:
        expected_revision = store.playlists.playlist_revision(account_id, provider_playlist_id)
        detail = with_retry(lambda: client.get_playlist(provider_playlist_id, limit=None))
        if not is_complete_playlist(detail):
            raise ValueError("YouTube did not return a complete playlist; cached membership preserved")
    else:
        if expected_revision is None:
            raise ValueError('A supplied playlist snapshot needs its pre-fetch revision')
        detail = validate_playlist(snapshot)
    track_ids = []
    detail_tracks = detail.get("tracks", [])
    for start in range(0, len(detail_tracks), 50):
        chunk = detail_tracks[start:start + 50]
        track_ids.extend(_upsert_tracks_batch(store, [
            {
                'video_id': t.get("videoId"),
                'title': t.get("title", ""),
                'artist': t.get('artist') or _artist(t),
                **source_fields(t),
                'thumbnail': t.get('thumbnail') or best_thumb(t.get("thumbnails")),
                'library': False,
            }
            for t in chunk
        ]))
    db_pid = store.playlists.publish_playlist_snapshot(
        account_id, provider_playlist_id, title, track_ids, now, expected_revision=expected_revision,
        thumbnail=best_thumb(detail.get("thumbnails")), created_at=created_at,
        remote_items=[{'video_id': track['videoId'], 'handle': track.get('setVideoId')}
                      for track in detail['tracks']])
    if db_pid is None:
        raise ValueError('Playlist changed locally during the read; newer edits kept. Retry refresh.')
    store.retry_insertions(db_pid, client, now, attempts=1)
    store.playlists.ensure_playlist_thumbnail(db_pid)
    _sync_generated_group(store, provider_playlist_id, detail.get('description'),
                          store.playlists.get_playlist_groups(),account_id)

def _sync_saved_albums_steps(store, clients, on_progress, *, schedule=None):
    """Refresh each complete account snapshot without deleting another account's evidence."""
    saved, snapshots, revisions = {}, {}, {}
    previous_saved_ids = store.collection.saved_album_ids() if schedule else set()
    configured = {identity.id for identity in store.accounts.get_accounts()}
    complete = bool(clients) and configured <= clients.keys()
    outcomes = {str(i): (retained(schedule.previous(i, "saved_albums"))
                           if schedule and not schedule.resource_due(i, "saved_albums") else
                           resource("skipped", "Account unavailable"))
                for i in configured - clients.keys()}
    for account_id, client in clients.items():
        check_stopping()
        if schedule and not schedule.resource_due(account_id, "saved_albums"):
            outcomes[str(account_id)] = retained(schedule.previous(account_id, "saved_albums"))
            complete = complete and outcomes[str(account_id)]["status"] == "complete"
            continue
        try:
            revisions[account_id] = store.collection.saved_album_revision(account_id)
            _emit(on_progress, "info", "Reading saved albums…", stage="albums")
            albums = with_retry(lambda: client.get_library_albums(limit=None), check_cancelled=check_stopping)
            if not isinstance(albums, list):
                raise ValueError("saved-album snapshot is unavailable")
            account = []
            for a in albums:
                bid = a.get("browseId")
                if not isinstance(bid, str) or not bid.strip():
                    raise ValueError("saved-album snapshot contains an unidentified album")
                account.append({"browse": bid, "title": a.get("title"),
                              "artist": ", ".join(x.get("name", "") for x in (a.get("artists") or [])),
                              "credits": a.get('artists'),
                              "year": a.get("year"), "type": a.get("type"),
                              "thumbnail": best_thumb(a.get("thumbnails"))})
            snapshots[account_id] = account
            outcomes[str(account_id)] = resource("complete", refreshed=len(albums))
        except WorkClosing:
            raise
        except Exception as e:  # noqa: BLE001
            complete = False
            logger.warning("saved-albums fetch failed: %s", e)
            outcomes[str(account_id)] = resource("skipped" if isinstance(e, BridgeError) else "failed",
                                                  "Saved albums unavailable.")
        yield
    if not snapshots:
        if schedule:
            tracks = ((yield from _materialize_album_tracks_steps(store, clients,
                       {a['browse']: a for a in store.collection.get_saved_albums()}, on_progress))
                      if schedule.resource_due(None, "album_tracks") else
                      retained(schedule.previous(None, "album_tracks")))
            mirror = schedule.previous(None, "saved_album_mirror")
            return outcomes, (retained(mirror) if mirror else
                              resource("skipped", "Complete account snapshots unavailable")), tracks
        _emit(on_progress, "info", "saved albums unchanged: no complete account snapshots")
        return outcomes, resource("skipped", "Complete account snapshots unavailable"), resource(
            "skipped", "Saved-album mirror unchanged")
    check_stopping()
    accepted = store.collection.replace_saved_album_snapshots(snapshots, expected_revisions=revisions)
    for account_id in snapshots.keys()-accepted:
        complete = False
        outcomes[str(account_id)] = resource('skipped', 'Account or saved library changed during fetch')
    if not accepted:
        _emit(on_progress, 'info', 'saved albums unchanged: account snapshots became stale')
        return outcomes, resource('skipped', 'Account snapshots became stale'), resource(
            'skipped', 'Saved-album mirror unchanged')
    saved = {a['browse']:a for a in store.collection.get_saved_albums()}
    _emit(on_progress, "info", f"saved albums: {len(saved)}")
    tracks = ((yield from _materialize_album_tracks_steps(store, clients, saved, on_progress))
              if schedule is None or schedule.resource_due(None, "album_tracks") or
              bool(saved.keys() - previous_saved_ids)
              else retained(schedule.previous(None, "album_tracks")))
    return outcomes, resource("complete" if complete else "partial", refreshed=len(saved)), tracks


def _sync_saved_albums(store, clients, on_progress, *, schedule=None):
    return _drain(_sync_saved_albums_steps(store, clients, on_progress, schedule=schedule))


def _materialize_album_tracks_steps(store, clients, saved, on_progress):
    """Fold each saved album's TRACKS into the library so they count in the taste corpus (the model
    is built from your tracks; metadata alone doesn't). Incremental: a cached full track list
    proves materialization. An incidental playlist track cannot stand in for a complete album."""
    from yt_playlist.controllers.youtube.accounts import catalog_client
    client = catalog_client(clients)
    if client is None:
        return resource("skipped", "Account unavailable")
    cached = store.collection.complete_album_tracklist_ids()
    todo = [bid for bid in saved if bid not in cached]
    if not todo:
        return resource("complete", refreshed=0)
    # Each album is a separate get_album network call, so stream one step per album (named, with a
    # running counter) instead of going silent for the whole batch. 258 of these is a long wait.
    _emit(on_progress, "info", f"folding in {len(todo)} saved album(s)…", count=len(todo))
    added = failed = 0
    for i, bid in enumerate(todo, 1):
        meta = saved[bid]
        _emit(on_progress, "step",
              f"albums › {i}/{len(todo)} {meta.get('title') or '(album)'}, {meta.get('artist') or '?'}",
              count=len(todo), index=i, stage="albums")
        try:
            album = with_retry(lambda: client.get_album(bid), check_cancelled=check_stopping)
            if not isinstance(album, dict) or not isinstance(album.get("tracks"), list):
                raise ValueError("album track list unavailable")
        except WorkClosing:
            raise
        except Exception as e:  # noqa: BLE001 - one album's failure shouldn't abort the rest
            logger.warning("album-tracks fetch failed for %s: %s", bid, e)
            _emit(on_progress, "err", f"Could not read album {meta.get('title') or bid}.")
            failed += 1
            yield
            continue
        album_items = []
        for t in (album or {}).get("tracks") or []:
            if not t.get("title"):
                continue
            artist = ", ".join(x.get("name", "") for x in (t.get("artists") or [])) or meta["artist"]
            album_items.append({
                'video_id': t.get("videoId"),
                'title': t.get("title"),
                'artist': artist,
                **source_fields({**t, 'album': {'name': meta['title'], 'id': bid},
                                 **({'year': album['year'], 'year_source': 'get_album.year'}
                                    if release_year(album.get('year')) else {}),
                                 'artists': t.get('artists') or album.get('artists')}),
                'thumbnail': t.get('thumbnail') or best_thumb(t.get('thumbnails')) or meta['thumbnail'],
            })
        if album_items:
            _upsert_tracks_batch(store, album_items)
            added += len(album_items)
        store.remember_album(bid, album, meta)
        if not store.collection.is_album_tracklist_complete(bid):
            failed += 1
        yield
    _emit(on_progress, "info", f"album tracks folded in: {added} from {len(todo)} album(s)")
    if failed:
        return resource("partial" if failed < len(todo) else "failed",
                        f"{failed} albums unavailable", refreshed=added, skipped=failed)
    return resource("complete", refreshed=added)


def _materialize_album_tracks(store, clients, saved, on_progress):
    return _drain(_materialize_album_tracks_steps(store, clients, saved, on_progress))


def sync_steps(store, clients, now, on_progress=None, on_auth_expired=None, on_auth_ok=None, *,
               automatic=False, retry_now=False, max_age_s=86400):
    schedule = Schedule(store.sync.state(), now, automatic=automatic, retry_now=retry_now, max_age_s=max_age_s)
    attempt_revision = store.sync.begin_attempt(now)
    labels = {idn.id: idn.label for idn in store.accounts.get_accounts()}
    accounts = {str(i): {"label": label, "status": "skipped", "resources": {
        name: (resource("skipped", "Awaiting import", _retained=True) if i in clients and schedule.resource_due(i, name) else
               resource("skipped", "Account unavailable") if schedule.resource_due(i, name) else
               retained(schedule.previous(i, name)))
        for name in ("playlist_listing", "playlists", "ratings", "history", "saved_songs", "saved_albums")}}
        for i, label in labels.items()}

    def checkpoint(account_id, resources):
        account = accounts.setdefault(str(account_id), {'label': labels.get(account_id), 'resources': {}})
        account['resources'].update(resources)
        account['status'] = 'partial'
        store.sync.checkpoint(now, {'status': 'partial', 'accounts': accounts, 'resources': {}},
                              expected_revision=attempt_revision, previous=schedule.state)

    for account_id, client in clients.items():
        check_stopping()
        try:
            accounts[str(account_id)] = yield from sync_identity_steps(
                store, account_id, client, now, on_progress=on_progress, label=labels.get(account_id),
                on_auth_expired=on_auth_expired, on_auth_ok=on_auth_ok, schedule=schedule,
                checkpoint=lambda resources, identity=account_id: checkpoint(identity, resources))
        except WorkClosing:
            raise
        except Exception:  # keep healthy accounts usable when another account fails
            logger.warning('sync failed for identity %s', account_id, exc_info=True)
            message = 'Sync could not finish.'
            _emit(on_progress, "err", f"{labels.get(account_id, account_id)}: {message}")
            accounts[str(account_id)] = {"label": labels.get(account_id), "status": "failed",
                "resources": {name: resource("failed", message)
                              for name in ("playlist_listing", "playlists", "ratings", "history", "saved_songs")}}
    albums, mirror, tracks = yield from _sync_saved_albums_steps(store, clients, on_progress, schedule=schedule)
    for account_id, account in accounts.items():
        account["resources"]["saved_albums"] = albums[account_id]
        account["status"] = combined_status(account["resources"].values())
        if all(item.get("_retained") for item in account["resources"].values()):
            account["_retained"] = True
    resources = {"saved_album_mirror": mirror, "album_tracks": tracks}
    status = combined_status([*accounts.values(), *resources.values()])
    result = store.sync.finish_attempt(now, {"status": status, "accounts": accounts, "resources": resources},
                                       expected_revision=attempt_revision, previous=schedule.state)
    # Recommendation grooming runs on its own cadence; sync only persists evidence.
    _emit(on_progress, "done" if status == "complete" else "info", f"sync {status}",
          final=True, outcome=status)
    return result


def sync_all(store, clients, now, on_progress=None, on_auth_expired=None, on_auth_ok=None, *,
             automatic=False, retry_now=False, max_age_s=86400):
    return _drain(sync_steps(store, clients, now, on_progress=on_progress,
        on_auth_expired=on_auth_expired, on_auth_ok=on_auth_ok,
        automatic=automatic, retry_now=retry_now, max_age_s=max_age_s))


_sync_all = sync_all
