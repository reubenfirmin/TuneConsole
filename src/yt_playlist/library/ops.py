"""PlaylistOps: a route-facing service facade over playlist operation owners.

Route handlers shouldn't thread the store, the per-identity client provider, and the clock
through every executor call. PlaylistOps binds those three once and exposes the high-level
playlist operations (merge, dupe-delete, keep-one, delete, move, undo) so the routes stay thin
and the orchestration lives in one place.

Shared song actions use ActionInputError for explicit validation. Provider, parser and
storage exceptions, including ValueError, must go through the caller's diagnostic handler.
"""
import json
import logging
from yt_playlist.controllers.youtube.accounts import client_for
from yt_playlist.core.action_errors import ActionInputError

from yt_playlist.library import cleanup_analysis as analysis
from yt_playlist.library import ratings
from yt_playlist.library.executor import (
    MergePlan, apply_result, delete_verified_copy, execute_planned, store_plan)
from yt_playlist.library.playlist_commands import (
    add_tracks_to_playlist, copy_or_move_playlist, delete_empty_playlist,
    delete_playlist, forget_empty_playlist, remove_track, rename_playlist, reorder_track)
from yt_playlist.library.playlist_creation import (
    copy_into_playlist, copy_playlist, create_playlist_from_album, create_playlist_from_song)
from yt_playlist.library.playlist_catalog import fetch_song_duration, search_versions
from yt_playlist.library.playlist_undo import undo_action
from yt_playlist.library.liked_music import LikedMusic
from yt_playlist.controllers.youtube.playlist_positions import retry_insertions
from yt_playlist.controllers.youtube.playlist_deletion import pending_deletion, reconcile_deletion
from yt_playlist.controllers.youtube.playlist_snapshot import http_status, read_playlist
from yt_playlist.library.playlist_policy import permission_fallback

logger = logging.getLogger("yt_playlist.ops")


class PlaylistOps:
    def __init__(self, store, client_provider, now_fn):
        self.store = store
        self._client_provider = client_provider
        self.now_fn = now_fn

    def _clients(self):
        return self._client_provider()

    def _client_for(self, playlist):
        try:
            return client_for(self.store,self._clients(),playlist_id=playlist.id)[1]
        except ActionInputError:
            return None

    # --- merge / duplicate resolution ---------------------------------------
    def apply_merge(self, playlist_ids, result_video_ids, keep, *, reviewed_draft=None, ordered_tids=None) -> dict:
        return apply_result(self.store, self._clients(), playlist_ids, result_video_ids, keep, self.now_fn(),
                            reviewed_draft=reviewed_draft, ordered_tids=ordered_tids)

    def delete_dupe(self, source, target) -> str:
        """Plan + remote-verified delete of `source` (keeping `target`). Returns the deleted title."""
        if source == target:
            raise ActionInputError('playlist_same')
        src, tgt = self.store.playlists.get_playlist(source), self.store.playlists.get_playlist(target)
        if src is None or tgt is None:
            raise ActionInputError('playlist_missing')
        aid = store_plan(self.store, MergePlan(source, target, [], []), "delete",
                         src.provider_playlist_id, self.now_fn())
        execute_planned(self.store, aid, self._clients(), self.now_fn())
        return src.title

    def keep_one(self, keep, copies) -> tuple:
        """Delete the other remote playlists in the confirmed group shown to the listener."""
        kept = self.store.playlists.get_playlist(keep)
        if kept is None or kept.provider_playlist_id not in copies:
            raise ActionInputError('playlist_missing')
        siblings = {remote: [] for remote in copies if remote and remote != kept.provider_playlist_id
                    and remote not in analysis.SYSTEM_PLAYLIST_IDS}
        for playlist in self.store.playlists.get_playlists():
            if playlist.provider_playlist_id in siblings:
                siblings[playlist.provider_playlist_id].append(playlist)
        deleted, errors = 0, []
        clients = self._clients()
        for memberships in siblings.values():
            if not memberships:
                continue
            # A lost receipt through any membership owns the remote object.
            # Never evade that uncertainty by trying another account.
            if any(pending_deletion(self.store, sib) is not None for sib in memberships):
                errors.append(f"{memberships[0].provider_playlist_id}: a deletion is unconfirmed. "
                              "Recheck its saved action before requesting another deletion.")
                continue
            candidates = [sib for sib in memberships if sib.account_id in clients]
            if not candidates:
                errors.append(f"{memberships[0].provider_playlist_id}: reconnect a playlist account.")
                continue
            for index, sib in enumerate(candidates):
                aid = None
                try:
                    # Capture the latest source for Undo without comparing it to the keeper again.
                    client = clients[sib.account_id]
                    snapshot = read_playlist(client, sib.provider_playlist_id)
                    aid = store_plan(self.store, MergePlan(sib.id, keep, [], []), "delete",
                                     sib.provider_playlist_id, self.now_fn())
                    delete_verified_copy(self.store, sib, client, snapshot, self.now_fn(), aid)
                    deleted += 1
                    break
                except Exception as exc:  # noqa: BLE001
                    action = self.store.actions.get_action(aid) if aid is not None else None
                    # Only a definitive permission refusal, durably recorded by
                    # the deletion gate, permits another membership attempt. The
                    # next account takes its own backup.
                    if permission_fallback(http_status(exc), action.status if action else None):
                        if index + 1 < len(candidates):
                            continue
                        errors.append(f"{sib.provider_playlist_id}: no connected account has permission to delete it.")
                    elif isinstance(exc, ActionInputError):
                        errors.append(exc)
                    elif isinstance(exc, ValueError):
                        errors.append(str(exc))
                    else:
                        logger.exception("keep-one delete of %s failed", sib.provider_playlist_id)
                        errors.append(f"{sib.provider_playlist_id}: unexpected error")
                    break
        return deleted, errors

    # --- deletes ------------------------------------------------------------
    def delete_empty(self, playlist_id) -> None:
        delete_empty_playlist(self.store, playlist_id, self._require_client(playlist_id), self.now_fn())

    def forget_empty(self, playlist_id) -> None:
        forget_empty_playlist(self.store, playlist_id, self.now_fn())

    def delete(self, playlist_id) -> None:
        delete_playlist(self.store, playlist_id, self._require_client(playlist_id), self.now_fn())

    def copy(self, playlist_ids, new_name) -> dict:
        if not playlist_ids:
            raise ValueError("no playlists to copy")
        return copy_playlist(self.store, playlist_ids, new_name, None, self.now_fn())

    def copy_into(self, source_ids, target_id) -> dict:
        """Copy the selected playlists' songs into an existing target playlist (the target's client)."""
        if not source_ids:
            raise ActionInputError('playlist_sources_required')
        return copy_into_playlist(self.store, source_ids, target_id, None, self.now_fn())

    def create_playlist_from_album(self, browse_id, name="") -> dict:
        """Create a new playlist from an album's tracks, under the master account."""
        if not browse_id:
            raise ActionInputError('album_required')
        account_id,client = client_for(self.store,self._clients())
        return create_playlist_from_album(self.store, browse_id, name, client, self.now_fn(), account_id)

    # --- shared song actions ------------------------------------------------
    def create_playlist_from_song(self, name, track) -> dict:
        accounts = self.store.accounts.get_accounts()
        account = next((a.id for a in accounts if a.is_master), accounts[0].id if accounts else None)
        return create_playlist_from_song(self.store, name, track, self.now_fn(), account)

    def add_song_to_playlist(self, playlist_id, track, **options) -> dict:
        pl = self.store.playlists.get_playlist(playlist_id)
        if pl is None:
            raise ActionInputError('playlist_missing')
        if pl.provider_playlist_id in analysis.SYSTEM_PLAYLIST_IDS:
            raise ActionInputError('playlist_regular_required')
        if playlist_id in self.store.playlists.playlist_ids_for_video(track["videoId"]):
            return {"added": 0, "already_present": True}
        return self.add_tracks(playlist_id, [track], **options)

    # --- alternate versions -------------------------------------------------
    def _alternates_for_track(self, client, title, artist, *, exclude=None) -> list:
        results = search_versions(client, title, artist, exclude=exclude)
        durations = self.store.tracks.durations_for_videos(
            [result['videoId'] for result in results if result['duration'] is None])
        for result in results:
            if result['duration'] is None and (durations.get(result['videoId']) or 0) > 0:
                result['duration'] = durations[result['videoId']]
        return results

    def find_alternates(self, playlist_id, video_id) -> list:
        """Search YouTube for alternate versions of a track already in the playlist."""
        track = next((t for t in self.store.charts.playlist_tracks_detail(playlist_id)
                      if t["video_id"] == video_id), None)
        if track is None:
            raise ActionInputError('playlist_song_missing')
        client = self._require_client(playlist_id)
        return self._alternates_for_track(client, track["title"], track["artist"], exclude=video_id)

    def find_track_alternates(self, *, video_id=None, recording_id=None, title='', artist='') -> tuple[dict, list]:
        """Search YouTube for alternate versions of a track outside a playlist (e.g. On Air)."""
        resolved_title, resolved_artist, exclude = (title or '').strip(), (artist or '').strip(), video_id
        detail = None
        if recording_id is not None:
            detail = self.store.tracks.recording_detail(recording_id)
        elif video_id:
            rec_id = self.store.tracks.recording_for_source(video_id)
            if rec_id is not None:
                detail = self.store.tracks.recording_detail(rec_id)
        if detail is not None:
            resolved_title = detail.get('title') or resolved_title
            resolved_artist = detail.get('artist') or resolved_artist
            exclude = exclude or detail.get('video_id')
        if not resolved_title:
            raise ActionInputError('song_required')
        _, client = client_for(self.store, self._clients())
        results = self._alternates_for_track(client, resolved_title, resolved_artist, exclude=exclude)
        for result in results:
            membership = self.store.tracks.song_library_membership(result['videoId'])
            owned = bool(membership['owned'])
            retained = bool(membership['retained'])
            query = ' '.join(part for part in (result.get('title'), result.get('artist')) if part).strip()[:80]
            if len(query) < 2:
                query = result['videoId']
            result.update(owned=owned, retained=retained, can_add=True,
                          can_remove=owned and not retained, query=query,
                          add_token=result.get('add_token') or '',
                          remove_token=result.get('remove_token') or '')
        return {'title': resolved_title, 'artist': resolved_artist, 'video_id': exclude or ''}, results

    def alternate_duration(self, playlist_id, video_id):
        """Fill a missing result time without repeating the search or saving a track."""
        client = self._require_client(playlist_id)
        return self._fill_duration(client, video_id)

    def track_alternate_duration(self, video_id):
        """Fill a missing alternate result duration without requiring a playlist."""
        _, client = client_for(self.store, self._clients())
        return self._fill_duration(client, video_id)

    def _fill_duration(self, client, video_id):
        duration = self.store.tracks.durations_for_videos([video_id]).get(video_id)
        return duration if duration and duration > 0 else fetch_song_duration(client, video_id)

    def add_tracks(self, playlist_id, tracks, after_video_id=None, *, suggestion=False, **options) -> dict:
        pl = self.store.playlists.get_playlist(playlist_id)
        if pl is None:
            raise ActionInputError('playlist_missing')
        # Liked Music is YouTube-managed and won't accept directly-added tracks, so "Add" (from an
        # alternate version or a 'complete this playlist' suggestion) becomes a *like*, the only thing
        # that actually lands a song in Liked Music. Every other playlist adds normally. (Ordering is
        # meaningless for likes, so after_video_id is ignored on that path.)
        if LikedMusic.is_lm(pl):
            client = self._require_client(playlist_id)
            return LikedMusic(self.store).add(playlist_id, tracks, client, self.now_fn())
        if any(all(track.get(key) is None for key in ('duration_s', 'duration_seconds', 'duration'))
               for track in tracks):
            client = self._client_for(pl)
            if client is not None:
                tracks = [{**track, 'duration': fetch_song_duration(client, track.get('videoId'))}
                          if all(track.get(key) is None for key in
                                 ('duration_s', 'duration_seconds', 'duration')) else track
                          for track in tracks]
        return self.store.playlists.append_video_tracks(playlist_id, tracks,
            after_video_id=after_video_id, suggestion=suggestion)

    def remove_track(self, playlist_id, video_id) -> dict:
        pl = self.store.playlists.get_playlist(playlist_id)
        if pl is None:
            raise ActionInputError('playlist_missing')
        # Liked Music has no removable playlist item: "remove" unlikes the song instead.
        if LikedMusic.is_lm(pl):
            client = self._require_client(playlist_id)
            return LikedMusic(self.store).remove(playlist_id, video_id, client, self.now_fn())
        saved = self.store.playlists.device_playlist(playlist_id)
        entry = next((item for item in saved['entries'] if item['primary_video_id'] == video_id), None) if saved else None
        if entry is None:
            raise ActionInputError('playlist_song_missing')
        self.store.playlists.edit_device_playlist(playlist_id, saved['content_hash'], 'remove', occurrence=entry['id'])
        return {'count': len(saved['entries']) - 1}

    def retry_track_placement(self, playlist_id) -> int:
        client = self._require_client(playlist_id)
        return retry_insertions(self.store, playlist_id, client, self.now_fn())

    def rename(self, playlist_id, title) -> dict:
        saved = self.store.playlists.device_playlist(playlist_id)
        if saved is None:
            if self.store.playlists.get_playlist(playlist_id) is None:
                raise ActionInputError('playlist_missing')
            raise ActionInputError('playlist_regular_required')
        self.store.playlists.edit_device_playlist(playlist_id, saved['content_hash'], 'settings', title=title)
        return {'title': title.strip()}

    def reorder_track(self, playlist_id, video_id, before_video_id) -> dict:
        saved = self.store.playlists.device_playlist(playlist_id)
        if saved is None:
            raise ActionInputError('playlist_regular_required')
        moved = next((item for item in saved['entries'] if item['primary_video_id'] == video_id), None)
        before = next((item for item in saved['entries'] if item['primary_video_id'] == before_video_id), None)
        if moved is None or (before_video_id and before is None):
            raise ActionInputError('playlist_song_missing')
        self.store.playlists.edit_device_playlist(playlist_id, saved['content_hash'], 'move',
            occurrence=moved['id'], before=before['id'] if before else None)
        return {'ok': True}

    def set_liked(self, video_id, on) -> dict:
        self.set_rating(video_id, "LIKE" if on else "INDIFFERENT")
        return {"liked": bool(on)}

    def set_rating(self, video_id, status, *, after_confirmed=None, acquisition=None, playback=None) -> dict:
        """Rate the exact requested video in the main account, including the playing song."""
        account_id,client = client_for(self.store,self._clients())
        native = ratings.set_rating(self.store, account_id, video_id, status, client, self.now_fn(),
                                    after_confirmed=after_confirmed, now_fn=self.now_fn, acquisition=acquisition,
                                    playback=playback)
        return {"likeStatus": status, **(native or {})}

    def _require_client(self, playlist_id):
        pl = self.store.playlists.get_playlist(playlist_id)
        if pl is None:
            raise ActionInputError('playlist_missing')
        client = self._client_for(pl)
        if client is None:
            raise ActionInputError('playlist_account_disconnected')
        return client

    # --- move between identities --------------------------------------------
    def move(self, playlist_id, target_identity, *, copy_only) -> dict:
        clients = self._clients()
        pl = self.store.playlists.get_playlist(playlist_id)
        if pl is None:
            raise ValueError("playlist no longer exists")
        src_client, tgt_client = clients.get(pl.account_id), clients.get(target_identity)
        if src_client is None or tgt_client is None:
            raise ValueError("missing client for an identity")
        return copy_or_move_playlist(self.store, playlist_id, target_identity, src_client, tgt_client,
                                     self.now_fn(), delete_source=not copy_only)

    # --- action queries -------------------------------------------------------
    def deletion_snapshot_report(self, action_id, entry_index) -> dict | None:
        """Inspect saved deletion intent even when sync has removed its local playlist row.

        Returns None when the action/entry doesn't exist (a 404 concern for the caller);
        raises ValueError/ActionInputError when the recorded account isn't currently available.
        """
        action = self.store.actions.get_action(action_id)
        entries = json.loads(action.undo_json or "{}").get("deletions", []) if action else []
        if entry_index < 0 or entry_index >= len(entries):
            return None
        entry = entries[entry_index]
        account_id, client = client_for(self.store, self._clients(), account_id=entry["identity"])
        owner = next((account for account in self.store.accounts.get_accounts() if account.id == account_id), None)
        if owner is None:
            raise ValueError("Saved account unavailable")
        return {"account_id": account_id, "action_id": action_id, "entry_index": entry_index,
                "reads": client.deletion_read_report(entry["ytm"], owner.brand_account_id)}

    # --- undo ---------------------------------------------------------------
    def recheck_deletion(self, action_id):
        return reconcile_deletion(self.store, action_id, self._clients(), self.now_fn())

    def undo(self, action_id) -> None:
        clients = self._clients()
        undo_action(self.store, action_id, clients, self.now_fn())
