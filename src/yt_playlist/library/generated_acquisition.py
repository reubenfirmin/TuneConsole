"""Generated playlist creation, quarantine, recipe materialization and unattended collection."""
import json
import logging
from types import SimpleNamespace

from yt_playlist.core.activity import WorkClosing
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.core.worker_coordinator import finalize, finalizer
from yt_playlist.library.playlist_backups import backup_playlist
from yt_playlist.library.playlist_catalog import fetch_song_duration
from yt_playlist.controllers.youtube.playlist_deletion import delete_backed_up, resume_gc_deletion
from yt_playlist.library import playlist_gc_retry
from yt_playlist.library.playlist_policy import collection_targets, generated_memberships
from yt_playlist.library.playlist_metadata import versioned_title
from yt_playlist.repos.base import GENERATED_GROUP
from yt_playlist.util.action_kinds import GC_GENERATED

logger = logging.getLogger(__name__)


class TrackLengthLimitError(ValueError):
    """The proposed set has no songs allowed by the current duration policy."""


def _gc_grace_elapsed(playlist, now, window):
    created = playlist.created_at if playlist.created_at is not None else playlist.first_seen
    return created is not None and created <= now - window


def _gc_eligible_now(store, playlist, now, window):
    scope = playlist.playlist_scope_id
    # Captured plays have priority over cleanup, including a play arriving
    # during backup. Let the journal's next turn publish its evidence first.
    return (store.playback_feedback.next_observation() is None
            and _gc_grace_elapsed(playlist, now, window)
            and store.playlists.is_quarantined_playlist(scope)
            and not store.charts.recently_played_playlist_scopes(now - window, now, scope=scope))


def _gc_protected(playlist, protected):
    return (playlist.provider_playlist_id in protected or playlist.id in protected
            or getattr(playlist, 'playlist_scope_id', None) in protected)


def _collect_without_mirror(store, playlist, now, window, check_time, protected_playlists):
    state = store.youtube.mirror_state(playlist.id)
    if state is None or state['provider_playlist_id'] is not None or state['mirror_attempt']:
        return None
    backup = backup_playlist(store, playlist.id, now, None)

    @finalizer
    def publish():
        with store.youtube.hold_mirror(playlist.id), atomic_write(store):
            current = store.playlists.get_playlist(playlist.id)
            fresh = store.youtube.mirror_state(playlist.id)
            if (current is None or not _gc_eligible_now(store, current, check_time(), window)
                    or _gc_protected(current, protected_playlists()) or fresh is None
                    or fresh['provider_playlist_id'] is not None
                    or any(fresh[key] != state[key] for key in
                           ('local_revision', 'title', 'account_id', 'playlist_scope_id', 'mirror_attempt'))):
                return None
            store.playlists.remove_playlist(playlist.id)
            store.actions.record_action(GC_GENERATED,
                json.dumps({'playlist_id': playlist.id, 'title': playlist.title}), '{}', 'executed',
                json.dumps({'backup': backup}), now)
        return {'ytm': None, 'playlist_id': playlist.id, 'title': playlist.title, 'backup': backup}

    return publish()


def _gc_targets(store, now, window, *, retry_only, protected=()):
    """Keep saved attempts discoverable even after sync prunes their local rows."""
    retries = playlist_gc_retry.deadlines(store)
    playlists, eligible = [], set()
    if not retry_only:
        playlists = store.playlists.get_quarantined_playlists()
        played = store.charts.recently_played_playlist_scopes(now - window, now)
        eligible = {pl.id for pl in playlists
                    if _gc_grace_elapsed(pl, now, window) and pl.playlist_scope_id not in played}
    return [playlist for playlist in collection_targets(playlists, eligible, retries, now)
            if not _gc_protected(playlist, protected)]


def gc_generated_playlists(store, clients, now, grace_days=None, *, retry_only=False, now_fn=None,
                           protected_playlists=tuple) -> list[dict]:
    """Collect unpromoted playlists after the creation and playback grace periods.

    Protect live playback separately from the stored play history. Each deletion
    uses the existing backup, recovery, and undo flow. Between
    sweeps, retry_only checks only saved attempts. The worker supplies its clock
    so the final eligibility check includes plays that arrived during backup.
    """
    from yt_playlist.rec import rec_params
    if grace_days is None:
        grace_days = rec_params.get_param(store, "generated_gc_days")
    window = grace_days * 86400.0
    check_time = now_fn if now_fn is not None else lambda: now
    clients = clients or {}
    collected = []
    for pl in _gc_targets(store, now, window, retry_only=retry_only, protected=protected_playlists()):
        if pl.provider_playlist_id is None:
            try:
                if result := _collect_without_mirror(store, pl, now, window, check_time, protected_playlists):
                    collected.append(result)
            except WorkClosing:
                raise
            except Exception:
                logger.warning('GC: could not collect saved playlist %s', pl.id, exc_info=True)
            continue
        client = clients.get(pl.account_id)
        if client is None:                                # can't delete remotely without its client
            continue
        try:
            if _gc_protected(pl, protected_playlists()):
                continue
            previous = playlist_gc_retry.read(store, pl)
            if (retry_only and previous is None) or (previous and previous["next_retry_at"] > now):
                continue
            current = store.playlists.get_playlist_for_account(pl.account_id, pl.provider_playlist_id)
            if current is not None:
                if not _gc_eligible_now(store, current, check_time(), window):
                    playlist_gc_retry.clear(store, pl.account_id, pl.provider_playlist_id)
                    continue
                pl = current
            else:
                action = (store.actions.get_pending_deletion(pl.account_id, pl.provider_playlist_id)
                          or store.actions.get_failed_deletion(pl.account_id, pl.provider_playlist_id))
                if action is None or action.kind != GC_GENERATED:
                    playlist_gc_retry.clear(store, pl.account_id, pl.provider_playlist_id)
                    continue
                entry = next(e for e in json.loads(action.undo_json)["deletions"]
                             if (e["identity"], e["ytm"]) == (pl.account_id, pl.provider_playlist_id))
                pl = SimpleNamespace(id=None, account_id=pl.account_id,
                                     provider_playlist_id=pl.provider_playlist_id,
                                     title=entry.get("title", pl.provider_playlist_id))
            state = playlist_gc_retry.begin(store, pl, now, previous)
            phase = "reconcile"
            try:
                backup_path = resume_gc_deletion(store, pl, clients, now)
                if backup_path is None:
                    if pl.id is None:
                        playlist_gc_retry.clear(store, pl.account_id, pl.provider_playlist_id)
                        continue
                    phase = "backup"
                    backup_path = backup_playlist(store, pl.id, now, client)
                    # Check the concrete destination after backup; a new play
                    # or adoption must keep this copy.
                    current = store.playlists.get_playlist_for_account(
                        pl.account_id, pl.provider_playlist_id)
                    if (current is None or not _gc_eligible_now(store, current, check_time(), window)
                            or _gc_protected(current, protected_playlists())):
                        playlist_gc_retry.clear(store, pl.account_id, pl.provider_playlist_id)
                        continue
                    pl = current
                    logger.warning("GC: deleting unplayed generated playlist %s (backup at %s)",
                                   pl.provider_playlist_id, backup_path)
                    phase = "delete"
                    delete_backed_up(store, pl, client, backup_path, now, kind=GC_GENERATED)
            except WorkClosing:
                raise
            except Exception as exc:  # one playlist's failure must not stop the sweep
                playlist_gc_retry.failed(store, pl, state, exc, phase)
                continue
            playlist_gc_retry.clear(store, pl.account_id, pl.provider_playlist_id)
            collected.append({"ytm": pl.provider_playlist_id, "title": pl.title, "backup": backup_path})
            if previous:
                logger.info("GC: resolved playlist %s (account %s) after %d attempts",
                            pl.provider_playlist_id, pl.account_id, state["attempts"])
        except WorkClosing:
            raise
        except Exception as exc:  # retain the journal if admission or retry storage fails
            logger.warning("GC: could not finish collection of playlist %s (account %s): %s",
                           pl.provider_playlist_id, pl.account_id, exc)
    return collected

def create_generated_playlist(store, title, tracks, client, now, account_id=None, group=None,
                              recipe=None, *, max_duration_s=None, on_created=None,
                              destination=(), policy='source') -> dict:
    """Save selected recommendations locally before publishing a YouTube mirror.

    All callers use the ordinary playlist controller. Unavailable accounts and
    interrupted provider writes cannot discard the selected occurrences.
    """
    from yt_playlist.rec import rec_params
    from yt_playlist.core.action_errors import ActionInputError
    from yt_playlist.util.version_policy import VersionSelection
    group = group or GENERATED_GROUP
    uniq = generated_memberships([t for t in tracks if t], destination, recipe=recipe, policy=policy)
    if not uniq:
        raise ValueError("no tracks to add")
    # Resolve times before any remote writes: Fresh discoveries often have no stored duration,
    # and finding a two-hour concert after adding it is too late (#44). Keep these copies so local
    # materialization reuses each result, including unknowns, without another lookup (#26).
    max_duration = rec_params.max_track_duration_s(store) if max_duration_s is None else max_duration_s
    eligible = []
    recording = not getattr(store, 'activity_paused', False)
    for t in uniq:
        dur = t.get("duration")
        if dur is None:
            dur = store.tracks.duration_for_video(t["video_id"])
        if dur is None:
            dur = store.tracks.known_duration(t.get("title") or "", t.get("artist") or "")
        if dur is None:
            if client is not None:
                dur = fetch_song_duration(client, t["video_id"])
            if dur is not None and recording:
                # Retain newly learned lengths even when every song is rejected,
                # so the next preview does not offer the same unusable DJ mix.
                def _record_duration():
                    with store._lock:
                        if not getattr(store, 'activity_paused', False):
                            store.tracks.observe_track_entry(
                                t["video_id"], t.get("title") or "", t.get("artist") or "",
                                now=now, duration_s=dur)
                finalize(_record_duration)
        eligible.append({**t, "duration": dur})
    eligible = generated_memberships(eligible, destination, recipe=recipe, policy=policy, maximum=max_duration)
    excluded = len(uniq) - len(eligible)
    uniq = eligible
    if not uniq:
        raise TrackLengthLimitError(
            f"No songs in this set are within the {max_duration / 60:g}-minute maximum track length "
            "set in Taste Model. Choose another set or increase the limit.")
    excluded_versions = 0
    if callable(policy_query := getattr(store.tracks, 'version_policy', None)):
        preview = (recipe or {}).get('version_policy') or {}
        current = policy_query(destination=[key for key, _ in destination])
        if (preview.get('membership_revision') is not None
                and preview['membership_revision'] != current['membership_revision']):
            raise ActionInputError('version_preview_changed')
        if current['confirmed_memberships']:
            keys = store.tracks.identity_keys_for_videos(t['video_id'] for t in uniq)
            selection = VersionSelection(current)
            versions = [t for t in uniq if selection.take(keys.get(t['video_id']))]
            excluded_versions = len(uniq) - len(versions)
            if excluded_versions and (recipe or {}).get('model') == 'cluster':
                raise ActionInputError('version_canvas_conflict')
            if excluded_versions and preview.get('membership_revision') is not None:
                raise ActionInputError('version_preview_changed')
            uniq = versions
            if not uniq:
                raise ActionInputError('version_destination_changed')
    title = (title or "Generated playlist").strip()
    if recipe is not None:                                # recipe-driven: version the title
        title = versioned_title(store, title)
        # NB: the mix is already DJ-ordered in the proto card (journeys.journey_order in home._carded),
        # so we persist the posted rows in the order the user actually saw: WYSIWYG. Re-ordering here
        # would diverge from the preview (the shuffle is seed-stable but its input differs once rows
        # are pruned). Pruning just drops rows; the survivors keep their already-good spacing.
    if not recording or getattr(store, 'activity_paused', False):
        # The local row must exist before a provider write can be offered.
        raise WorkClosing('Playlist save paused while the library is read-only')
    local_id = store.playlists.create_video_playlist(
        title, uniq, account_id=account_id, generated=True, now=now)
    scope = store.playlists.get_playlist(local_id).playlist_scope_id
    if group != GENERATED_GROUP:
        store.playlists.set_playlist_group(scope, group)
    if recipe is not None:
        store.playlist_recipes.set_recipe(scope, recipe, now)
    remote = None
    if client is not None and account_id is not None:
        try:
            store.youtube.reconcile_mirror(local_id, {account_id: client})
            remote = store.playlists.get_playlist(local_id).provider_playlist_id
        except Exception:
            # The authoritative playlist and durable attempt remain available
            # while the mirror worker waits for the provider or account.
            logger.warning('Generated playlist mirror is pending for %s', local_id, exc_info=True)
    if remote is not None and on_created is not None:
        on_created(remote, title)
    return {'new_ytm': remote, 'pid': local_id, 'title': title, 'added': len(uniq),
            'skipped': excluded + excluded_versions, 'excluded_versions': excluded_versions,
            'tracks': uniq}
