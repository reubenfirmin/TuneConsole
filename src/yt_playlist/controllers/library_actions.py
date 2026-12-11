"""Complete library actions over explicit repositories and existing mutation owners.

Mutation owners retain their durable claims, backups and uncertain-write receipts.
Saved local membership drives queue delivery independently of provider mirroring.
"""
import json

from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.core.music_api_contract import CreateMusicPlaylist, TrackSelection
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.library.cleanup_analysis import SYSTEM_PLAYLIST_IDS
from yt_playlist.library.playlist_metadata import PROMOTED_DESCRIPTION
from yt_playlist.library.playlist_writes import PlaylistAddUncertain
from yt_playlist.library.playlist_deletion import delete_saved_playlist, queue_playlist_delete
from yt_playlist.repos.base import GENERATED_GROUP


def destinations(playlists, labels, connected, containing):
    eligible = [p for p in playlists if p.provider_playlist_id not in SYSTEM_PLAYLIST_IDS]
    return dict(playlists=[dict(id=p.id, title=p.title, identity=labels.get(p.account_id, ''),
                                already_present=p.id in containing)
                            for p in sorted(eligible, key=lambda p: (p.title.casefold(), p.id))],
                multiple_identities=len(connected) > 1)


class LibraryActions:
    def __init__(self, playlists, accounts, charts, tracks, recipes, events, queue, *,
                 ops, clients, now, measure, respond, refresh_player, refresh_cleanup,
                 refresh_content, wake_enrichment, identity, logger, music=None,
                 playlist_created=lambda pid, track, **options: None, playlist_changed=lambda pid: None):
        self.playlists, self.accounts, self.charts, self.tracks = playlists, accounts, charts, tracks
        self.recipes, self.events, self.queue = recipes, events, queue
        self.ops, self.clients, self.now = ops, clients, now
        self.measure, self.respond, self.refresh_player = measure, respond, refresh_player
        self.refresh_cleanup, self.refresh_content = refresh_cleanup, refresh_content
        self.wake_enrichment, self.identity, self.logger = wake_enrichment, identity, logger
        self.music = music
        self.playlist_created, self.playlist_changed = playlist_created, playlist_changed

    def destinations(self, video_id=None, *, recording_id=None):
        if recording_id is not None:
            if not (track := self.tracks.recording_detail(recording_id)):
                raise ValueError('Track not found')
            containing = {item['id'] for item in track['playlists']}
        else:
            containing = self.playlists.playlist_ids_for_video(video_id)
        return destinations(self.playlists.get_playlists(),
                            {a.id: a.label for a in self.accounts.get_accounts()}, self.clients() or {},
                            containing)

    def generated(self, pid):
        playlist = self.playlists.get_playlist(pid)
        return bool(playlist and self.playlists.is_quarantined_playlist(playlist.playlist_scope_id))

    def album_row(self, browse, video):
        return next((dict(t=track, idx=index) for index, track in
                     enumerate(self.charts.album_tracks_detail(browse), 1) if track['video_id'] == video), None)

    def metadata(self, video_id, changes, observation, *, recording_id=None):
        if changes:
            if recording_id is not None:
                self.tracks.update_recording_metadata(recording_id, changes)
                detail = self.tracks.recording_detail(recording_id)
                self.refresh_content(keys=[detail['identity_key']])
            else:
                self.tracks.update_metadata(video_id, changes, observation={**observation, 'created_at': self.now()})
                self.refresh_content(video_ids=[video_id])

    def edit_field(self, video_id, field, value=None, *, reset=False):
        if not video_id:
            raise ActionInputError('track_required')
        tid = self.tracks.track_ids_for_videos([video_id]).get(video_id)
        if tid is None:
            raise ActionInputError('track_missing')
        if field not in ('title', 'artist', 'genre', 'year') or reset and field not in ('title', 'artist'):
            raise ActionInputError('track_field_invalid')
        method = getattr(self.tracks, ('reset_track_' if reset else 'set_track_') + field)
        method(tid) if reset else method(tid, value)
        if field in ('genre', 'year'):
            self.refresh_content(video_ids=[video_id])

    def _refresh(self, pid):
        # Queue changes follow the saved edit and its retained explicit Play
        # intent. Now-playing observations and extension replies are display
        # evidence only; neither is permission to deliver this ordered edit.
        self.playlist_changed(pid)
        playlist = self.playlists.get_playlist(pid)
        if playlist:
            self.refresh_player(playlist.provider_playlist_id)

    def _save_song_membership(self, pid, track):
        saved = self.playlists.device_playlist(pid)
        entry = next(item for item in saved['entries']
                     if track.get('recording_id') == item['recording_id'] or
                     track.get('videoId') and track['videoId'] == item['primary_video_id'])
        self.tracks.add_library_membership(entry['track_source_id'], self.now())

    def create_song(self, name, track, *, playback_intent=None):
        if recording := track.get('recording_id'):
            result = self.music().create_playlist(CreateMusicPlaylist(name=name,
                tracks=[TrackSelection(track_id=recording)]))
            if result['status'] != 'confirmed':
                raise ActionInputError('song_add_rejected')
            self._save_song_membership(result['playlist_id'], track)
            detail = self.tracks.recording_detail(recording)
            self.measure('save', self.now(), keys=[detail['identity_key']],
                         event_id=f"song-create:{result['playlist_id']}")
            self.playlist_created(result['playlist_id'], track, intent=playback_intent)
            return {'db_pid': result['playlist_id'], 'title': name, 'added': bool(result['added'])}
        try:
            result = self.ops.create_playlist_from_song(name, track)
        except PlaylistAddUncertain as failure:
            if track['videoId'] in failure.confirmed:
                self.measure('save', self.now(), video_id=track['videoId'],
                             event_id=f"song-create:{getattr(failure, 'local_playlist_id', failure.playlist_id)}")
            raise
        if result['added']:
            self._save_song_membership(result['db_pid'], track)
            self.measure('save', self.now(), video_id=track['videoId'], event_id=f"song-create:{result['db_pid']}")
            self.playlist_created(result['db_pid'], track, intent=playback_intent)
        return result

    def add_song(self, pid, track, **options):
        if recording := track.get('recording_id'):
            playlist = self.playlists.get_playlist(pid)
            if playlist is None:
                raise ActionInputError('playlist_missing')
            api = self.music()
            result = api.add_recording(pid, TrackSelection(track_id=recording), **options)
            if result['added']:
                self._save_song_membership(pid, track)
                detail = self.tracks.recording_detail(recording)
                self.measure('save', self.now(), keys=[detail['identity_key']])
            self._refresh(pid)
            return {**result, 'playlist': playlist}
        try:
            result = self.ops.add_song_to_playlist(pid, track, **options)
        except PlaylistAddUncertain as failure:
            if track['videoId'] in failure.confirmed:
                self.measure('save', self.now(), video_id=track['videoId'], generated=self.generated(pid))
                self._refresh(pid)
            raise
        if not result.get('already_present') and not result['added']:
            raise ActionInputError('song_add_rejected')
        if result['added'] and not result.get('already_present'):
            self._save_song_membership(pid, track)
            self.measure('save', self.now(), video_id=track['videoId'], generated=self.generated(pid))
        self._refresh(pid)
        return {**result, 'playlist': self.playlists.get_playlist(pid)}

    def add_tracks(self, pid, tracks, after_video_id=None, *, suggestion=False, allow_version_conflict=False):
        before = {t['video_id'] for t in self.charts.playlist_tracks_detail(pid)}
        try:
            options = {key: True for key, used in
                       [('suggestion', suggestion), ('allow_version_conflict', allow_version_conflict)] if used}
            result = self.ops.add_tracks(pid, tracks, after_video_id, **options)
        except PlaylistAddUncertain as failure:
            # The write owner has already retained the confirmed subset. Publish
            # effects for that subset once, then preserve its recovery receipt.
            self._added_effects(pid, tracks, before, after_video_id, suggestion,
                                confirmed=set(failure.confirmed))
            raise
        return self._added_effects(pid, tracks, before, after_video_id, suggestion, result=result)

    def _added_effects(self, pid, tracks, before, after_video_id, suggestion, *, confirmed=None, result=None):
        self._refresh(pid)
        details = self.charts.playlist_tracks_detail(pid)
        added = {t['video_id'] for t in details} - before
        if confirmed is not None:
            added &= confirmed
        for track in tracks:
            vid = track.get('videoId')
            if vid in added:
                self.measure('save', self.now(), video_id=vid, generated=self.generated(pid))
        if after_video_id:
            try:
                identity = self.identity()
                playlist = self.playlists.get_playlist(pid)
                if identity is not None and playlist:
                    choices = [(track['videoId'],
                                json.dumps({'old': after_video_id, 'new': track['videoId']}), self.now())
                               for track in tracks if track.get('videoId') in added]
                    if choices:
                        self._record_alternate_choices(identity, playlist.provider_playlist_id, choices)
            except Exception:
                self.logger.debug('alternate choice evidence unavailable', exc_info=True)
        row = next((t for t in reversed(details) if t['video_id'] == tracks[0].get('videoId')), None) if suggestion else None
        if row and not row.get('genre'):
            self.queue.requeue_enrichment([row['track_id']])
            self.wake_enrichment()
        return dict(result=result, added=row, details=details)

    @finalizer
    def _record_alternate_choices(self, identity, playlist_id, choices):
        for video_id, payload, at in choices:
            self.events.record_player_event(identity, 'alt_version', video_id, None, None,
                                            playlist_id, payload, at)

    def mutate(self, command, pid, *args, occurrence=None, before_occurrence=None):
        if command == 'retry_track_placement':
            # This retries a pending YouTube placement receipt, even when the
            # playlist's membership is now owned by the local playlist editor.
            result = self.ops.retry_track_placement(pid)
            self._refresh(pid)
            return result
        saved = self.playlists.device_playlist(pid)
        if saved is not None:
            options = {}
            if command == 'rename':
                action, options = 'settings', dict(title=args[0])
            elif command in ('remove_track', 'reorder_track'):
                if occurrence is None:
                    selected = next((item for item in saved['entries']
                                     if item['primary_video_id'] == args[0]), None)
                    occurrence = selected['id'] if selected else None
                if occurrence is None:
                    raise ActionInputError('playlist_song_missing')
                if command == 'remove_track':
                    action, options = 'remove', dict(occurrence=occurrence)
                else:
                    if before_occurrence is None and len(args) > 1 and args[1]:
                        successor = next((item for item in saved['entries']
                                          if item['primary_video_id'] == args[1]), None)
                        if successor is None:
                            raise ActionInputError('playlist_song_missing')
                        before_occurrence = successor['id']
                    action, options = 'move', dict(occurrence=occurrence, before=before_occurrence)
            else:
                raise ValueError('A playlist entry is required')
            result = self.playlists.edit_device_playlist(pid, saved['content_hash'], action, **options)
        else:
            result = getattr(self.ops, command)(pid, *args)
        self._refresh(pid)
        return result

    def copy_into(self, ids, target):
        result = self.ops.copy_into(ids, target)
        self._refresh(target)
        return result

    def copy(self, ids, name):
        return self.ops.copy(ids, name)

    def titles(self, ids):
        return {pid: pl.title if (pl := self.playlists.get_playlist(pid)) else f'Playlist #{pid}' for pid in ids}

    def unconfirmed(self, failure):
        account = getattr(failure, 'account_id', None)
        if account is not None:
            return self.playlists.get_playlist_for_account(account, failure.playlist_id)
        # A legacy receipt without ownership cannot select between two saved
        # memberships of the same remote object.
        matches = [p for p in self.playlists.get_playlists() if p.provider_playlist_id == failure.playlist_id]
        return matches[0] if len(matches) == 1 else None

    def group(self, ids, name):
        for pid in ids:
            playlist = self.playlists.get_playlist(pid)
            if playlist:
                self.playlists.set_playlist_group(playlist.playlist_scope_id, name)

    def promote(self, pid):
        playlist = self.playlists.get_playlist(pid)
        if playlist is None:
            return
        generated = self.generated(pid)
        scope = playlist.playlist_scope_id
        self.playlists.adopt_generated_playlist(scope)
        if self.playlists.get_playlist_groups().get(scope) == GENERATED_GROUP:
            self.playlists.set_playlist_group(scope, '')
        if generated:
            event = f'promote:{playlist.provider_playlist_id}'
            self.measure('promotion', self.now(), playlist_id=pid, event_id=event)
            recipe = self.recipes.get_recipe(scope) or {}
            if recipe.get('opportunity_id') and recipe.get('option_id'):
                self.respond(recipe['opportunity_id'], 'promote', self.now(), option_id=recipe['option_id'],
                             action_id=event, details={'playlist_id': pid})
        client = (self.clients() or {}).get(playlist.account_id)
        if client:
            try:
                client.edit_playlist(playlist.provider_playlist_id, description=PROMOTED_DESCRIPTION)
            except Exception:
                self.logger.warning('promotion marker not confirmed: %s', playlist.provider_playlist_id, exc_info=True)

    def delete(self, ids):
        queued = []
        for pid in dict.fromkeys(ids):
            playlist = self.playlists.get_playlist(pid)
            if playlist is None:
                continue
            try:
                if playlist.provider_playlist_id in SYSTEM_PLAYLIST_IDS:
                    self.playlists.hide_playlist(playlist.playlist_scope_id)
                elif playlist.provider_playlist_id is None:
                    delete_saved_playlist(self.ops.store, pid, self.now())
                else:
                    queued.append(queue_playlist_delete(self.ops.store, pid, self.now()))
                if playlist.provider_playlist_id not in SYSTEM_PLAYLIST_IDS:
                    self.refresh_player(playlist.provider_playlist_id)
            except Exception:
                self.logger.exception('local playlist deletion failed: %s', pid)
        return queued
