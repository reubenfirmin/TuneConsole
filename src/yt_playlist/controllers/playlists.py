"""Ordered playlist edits, imports, snapshots and local playback context."""
from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.controllers.youtube.playlist_snapshot import remote_items, validate_playlist
from yt_playlist.util.music_catalog import source_fields
from yt_playlist.util.thumbnails import best_thumb
from yt_playlist.util.version_policy import VersionSelection
from yt_playlist.library.playlist_metadata import (
    GENERATED_DESCRIPTION, PROMOTED_DESCRIPTION, content_hash, is_generated_description)
from yt_playlist.repos.models import PlaylistMemberships
from yt_playlist.repos.base import GENERATED_GROUP


def media_kind(video_types, *, populated):
    kinds = {'audio' if value == 'MUSIC_VIDEO_TYPE_ATV' else 'video'
             for value in video_types if value is not None}
    if len(kinds) > 1:
        return 'mixed'
    return next(iter(kinds)) if kinds else 'mix' if populated else ''


class Playlists:
    def __init__(self, repository, tracks, radio, guard, *, snapshot=lambda identity: None,
                 changed=lambda before, identity: None, watching=lambda: False,
                 wake=lambda *_args: None, forgotten=lambda identity: None,
                 library_published=None):
        self.repository, self.tracks, self.radio, self.guard = repository, tracks, radio, guard
        self.snapshot, self.changed = snapshot, changed
        self.watching = watching
        self.wake = wake
        self.forgotten = forgotten
        self.library_published = library_published

    def playback_context_playlist(self, account_id, reference):
        return self.repository.playback_context_playlist(account_id, reference)

    def playback_context_entries(self, playlist_id):
        return self.repository.playback_context_entries(playlist_id)

    def observed_playback_occurrence(self, playlist_id, playing, *, account_id=None):
        from yt_playlist.library.playback_context import matching_occurrence
        playlist = self.repository.get_playlist(playlist_id)
        if playlist is None or account_id is not None and playlist.account_id not in (None, account_id):
            return None
        match = matching_occurrence(self.playback_context_entries(playlist_id), playing, self.tracks)
        return match['id'] if match is not None else None

    def device_playlist(self, playlist_id):
        return self.repository.device_playlist(playlist_id)

    def device_playlist_entry(self, playlist_id, occurrence):
        return self.repository.device_playlist_entry(playlist_id, occurrence)

    @staticmethod
    def _video_input(track, video=None):
        """Keep supplied source evidence for every playlist ingestion path."""
        video = video or track.get('video_id') or track.get('videoId')
        if not video:
            raise ValueError('A selected YouTube source needs its video ID')
        artist = track.get('artist') or ''
        if not artist and (track.get('credits') or track.get('artists')):
            artist = ', '.join(person.get('name') or '' for person in track.get('credits') or track['artists']
                               if isinstance(person, dict))
        return dict(video_id=video, title=track.get('title') or '', artist=artist, **source_fields(track),
            thumbnail=track.get('thumbnail') or best_thumb(track.get('thumbnails')), library=False)

    def observe_video(self, track, *, video=None):
        return self.tracks.upsert_track(**self._video_input(track, video))

    def video_entries(self, tracks):
        tracks = list(tracks)
        sources = self.tracks.upsert_tracks_batch([self._video_input(track) for track in tracks])
        # Resolve recording identities after local matching has finished for the whole selection.
        return [(source, self.tracks.catalog_subject(source)['recording_id'], track.get('recording_reference'))
                for source, track in zip(sources, tracks, strict=True)]

    def create_video_playlist(self, title, tracks, *, account_id=None, generated=False, now=None,
                              creation_key=None):
        """Save selected YouTube sources in their exact order before mirror network work."""
        entries = self.video_entries(tracks)
        return self.create_device_playlist(title, entries, generated=generated,
                                           account_id=account_id, now=now, creation_key=creation_key)

    def save_import_selection(self, title, selected, *, new_slots, account_id, creation_key, now,
                              existing_id=None, library_origin=None, mirror_attempt=None):
        """Save source-slot occurrences before any provider import work."""
        ordered = [(slot, {**track, 'recording_reference': f'{creation_key}:{slot}'})
                   for slot, track in selected]
        entries = self.video_entries([track for _, track in ordered])
        return self._publish_import_selection(title, ordered, entries, new_slots=new_slots,
            account_id=account_id, creation_key=creation_key, now=now,
            existing_id=existing_id, library_origin=library_origin, mirror_attempt=mirror_attempt)

    @finalizer
    def _publish_import_selection(self, title, ordered, entries, *, new_slots, account_id,
                                  creation_key, now, existing_id, library_origin, mirror_attempt):
        playlist_id = existing_id or self.create_device_playlist(
            title, entries, account_id=account_id, creation_key=creation_key, now=now,
            mirror_attempt=mirror_attempt)
        self.repository.claim_import_occurrences(playlist_id, [
            (slot, entry[0], track['videoId'], entry[2], entry[1])
            for (slot, track), entry in zip(ordered, entries)], now=now,
            library_origin=library_origin)
        self.add_import_matches(playlist_id, [(slot, entry) for (slot, _), entry in zip(ordered, entries)
                                              if slot in new_slots])
        return playlist_id

    def append_video_tracks(self, playlist_id, tracks, *, after_video_id=None, suggestion=False):
        entries = self.video_entries(tracks)
        return self._publish_video_append(playlist_id, tracks, entries,
            after_video_id=after_video_id, suggestion=suggestion)

    @finalizer
    def _publish_video_append(self, playlist_id, tracks, entries, *, after_video_id, suggestion):
        with self.guard():
            saved = self.device_playlist(playlist_id)
            if saved is None:
                raise ValueError('Playlist not found')
            membership_revision = None
            if suggestion:
                policy = self.tracks.version_policy()
                keys = self.tracks.identity_keys_for_videos(
                    [track.get('video_id') or track.get('videoId') for track in tracks])
                selection = VersionSelection(policy, existing=[item['identity_key'] for item in saved['entries']])
                if any(not selection.take(key) for key in keys.values()):
                    raise ActionInputError('version_destination_changed')
                membership_revision = policy['membership_revision']
            action, occurrence = 'append', None
            if after_video_id is not None:
                anchor = next((item for item in saved['entries']
                               if item['primary_video_id'] == after_video_id), None)
                if anchor is None:
                    raise ValueError('Anchor song is not in the playlist')
                action, occurrence = 'insert_after', anchor['id']
            self.edit_device_playlist(playlist_id, saved['content_hash'], action,
                occurrence=occurrence, added=entries, membership_revision=membership_revision)
        return {'added': len(entries), 'skipped': 0}

    def append_video_tracks_once(self, playlist_id, tracks, key):
        """Persist a checkpointed append exactly once before remote work."""
        selected = [{**track, 'recording_reference': f'{key}:{slot}'}
                    for slot, track in enumerate(tracks)]
        entries = self.video_entries(selected)
        self.add_import_matches(playlist_id, list(enumerate(entries)))

    @finalizer
    def create_device_playlist(self, title, entries, **options):
        with self.guard():
            identity = self.repository.create_device_playlist(title, entries, **options)
            self.changed(None, identity)
            self.wake(identity)
            return identity

    def prepare_saved_playlist_restore(self, saved, projection, detail):
        """Restore saved choices and anchored gaps alongside verified remote changes.

        Match only the projection captured with the backup. Unpublished saved songs
        stay in their gaps; fresh provider occurrences are added in provider order.
        Playback availability changing since deletion cannot change these matches.
        """
        detail = validate_playlist(detail)
        # The backup and provider detail are captured inputs. Resolve new
        # sources before publication; matching must never reserve the writer.
        by_id = {entry['id']: entry for entry in saved['entries']}
        remaining = list(projection)
        matched = []
        for item, track in zip(remote_items(detail), detail['tracks']):
            prior = next((old for old in remaining if old['video_id'] == item['video_id']), None)
            if prior is not None:
                remaining.remove(prior)
                entry = by_id[prior['local_id']]
            else:
                entry = self.video_entries([track])[0]
            matched.append((prior['local_id'] if prior else None, item, entry))
        surviving = {identity for identity, _, _ in matched if identity is not None}
        buckets, anchor = {None: []}, None
        for entry in saved['entries']:
            if entry['id'] in surviving:
                anchor = entry['id']
            else:
                buckets.setdefault(anchor, []).append(entry)

        def values(entry):
            if not isinstance(entry, dict):
                return entry
            return tuple(entry[key] for key in ('track_source_id', 'recording_id', 'recording_reference'))

        entries = [values(entry) for entry in buckets[None]]
        positions = []
        for identity, item, entry in matched:
            positions.append((len(entries), item))
            entries.append(values(entry))
            if identity is not None:
                entries.extend(values(entry) for entry in buckets.get(identity, ()))
        return entries, positions

    @finalizer
    def publish_saved_playlist_restore(self, saved, entries, positions, *, account_id, remote, now):
        with self.guard():
            playlist_id = self.repository.restore_saved_playlist(saved['title'], entries,
                account_id=account_id, remote=remote, remote_positions=positions,
                generated=bool(saved['device_generated']), now=now)
            self.changed(None, playlist_id)
            self.wake(playlist_id)
            return playlist_id

    @finalizer
    def add_import_matches(self, playlist_id, entries):
        with self.guard():
            before = self.snapshot(playlist_id)
            changed = self.repository.add_import_matches(playlist_id, entries)
            if changed:
                self.changed(before, playlist_id)
                self.wake(playlist_id)
            return changed

    @finalizer
    def prepare_transfer_copy(self, source_id, account_id, title, now, projection):
        with self.guard():
            identity, attempt, create_remote, created = self.repository.prepare_transfer_copy(
                source_id, account_id, title, now, projection)
            if created:
                self.changed(None, identity)
                self.wake(identity)
            return identity, attempt, create_remote

    @finalizer
    def reject_transfer_create(self, playlist_id, marker):
        with self.guard():
            return self.repository.reject_transfer_create(playlist_id, marker)

    @finalizer
    def publish_transfer_copy(self, playlist_id, account_id, remote_id, marker,
                              title, now, remote_post, *, pending=False):
        with self.guard():
            identity = self.repository.publish_transfer_copy(
                playlist_id, account_id, remote_id, marker, title, now, remote_post,
                pending=pending)
            self.changed(None, identity)
            self.wake(identity)
            return identity

    @finalizer
    def edit_device_playlist(self, playlist_id, revision, action, **options):
        with self.guard():
            before = self.snapshot(playlist_id)
            result = self.repository.edit_device_playlist(playlist_id, revision, action, **options)
            if result:
                self.changed(before, playlist_id)
                self.wake(playlist_id)
            return result

    @finalizer
    def replace_device_playlist(self, playlist_id, entries, *, now=None):
        with self.guard():
            before = self.snapshot(playlist_id)
            revision = self.repository.replace_device_playlist(playlist_id, entries, now=now)
            if revision is not None:
                self.changed(before, playlist_id)
                self.wake(playlist_id)
            return revision

    def cleanup_attempts(self):
        return self.repository.cleanup_attempts()

    def cleanup_retry_deadlines(self):
        return self.repository.cleanup_retry_deadlines()

    def cleanup_attempt(self, account_id, remote):
        return self.repository.cleanup_attempt(account_id, remote)

    @finalizer
    def set_cleanup_attempt(self, account_id, remote, state):
        return self.repository.set_cleanup_attempt(account_id, remote, state)

    def count_title_prefix(self, prefix):
        return self.repository.count_title_prefix(prefix)

    def radio_playlist_ids(self):
        return self.radio.playlist_ids()

    def mark_generated_playlist(self, ytm, description=None):
        self.repository.set_playlist_provenance(ytm, origin='tuneconsole', adopted=False,
                                                description=description or GENERATED_DESCRIPTION)

    def adopt_generated_playlist(self, ytm):
        self.repository.adopt_generated_playlist(ytm, PROMOTED_DESCRIPTION)

    @finalizer
    def reconcile_playlist_provenance(self, ytm, description, *, account_id=None):
        with self.guard():
            scope = self.repository.playlist_reference(ytm, account_id)
            current = self.repository.playlist_provenance(scope)
            promoted = PROMOTED_DESCRIPTION.casefold() in (description or '').casefold()
            if promoted or is_generated_description(description) or current['origin'] == 'tuneconsole':
                # A stale remote marker cannot undo explicit local adoption.
                adopted = promoted or (current['origin'] == 'tuneconsole' and current['adopted'])
                self.repository.set_playlist_provenance(scope, origin='tuneconsole', adopted=adopted,
                    description=description if description is not None else current['description'])

    def playlist_kind(self, playlist_id):
        values = self.repository.playlist_video_types(playlist_id)
        return media_kind(values, populated=bool(values))

    def listing_rows(self, *, gap_seconds, playlist_ids=None):
        return self.repository.listing_rows(gap_seconds=gap_seconds, playlist_ids=playlist_ids)

    def cleanup_memberships(self):
        facts = self.repository.cleanup_membership_facts(GENERATED_GROUP)
        keys = {identity: tuple(values) for identity, values in facts['keys'].items()}
        kinds = {playlist.playlist_scope_id: media_kind(facts['types'][playlist.id], populated=bool(keys[playlist.id]))
                 for playlist in facts['playlists']}
        return PlaylistMemberships(facts['playlists'], keys, kinds, facts['excluded'])

    @finalizer
    def publish_playlist_snapshot(self, account_id, provider_playlist_id, title, track_ids, now, *,
                                  expected_revision, thumbnail=None, created_at=None,
                                  remote_items=None):
        with self.guard():
            if self.repository.playlist_revision(account_id, provider_playlist_id) != expected_revision:
                return None
            facts = self.repository.snapshot_track_facts(track_ids)
            entries = {row['id']: row['identity_key'] for row in facts}
            previous = self.repository.get_playlist_for_account(account_id, provider_playlist_id) if self.watching() else None
            before = self.snapshot(previous.id) if previous else None
            result = self.repository.publish_playlist_snapshot(account_id, provider_playlist_id, title, track_ids, now,
                expected_revision=expected_revision, digest=content_hash(entries.values()),
                thumbnail=thumbnail, created_at=created_at, remote_items=remote_items)
            if result is not None:
                self.changed(before, result)
                if self.library_published is not None:
                    self.library_published(now)
            return result

    @finalizer
    def set_song_liked(self, account_id, video_id, on):
        self.set_songs_liked(account_id, {video_id: on})

    @finalizer
    def set_songs_liked(self, account_id, updates):
        if not updates:
            return
        with self.guard():
            lm_id = self.repository.liked_membership_playlist(account_id, 'LM')
            if lm_id is not None:
                self.repository.set_liked_memberships(lm_id, updates, require_library=True)

    def playlist_reference(self, ytm, account_id=None):
        return self.repository.playlist_reference(ytm, account_id)

    def playlist_provenance(self, ytm, *, account_id=None):
        return self.repository.playlist_provenance(ytm, account_id=account_id)

    @finalizer
    def set_playlist_provenance(self, ytm, *, origin, adopted, description=None, account_id=None):
        return self.repository.set_playlist_provenance(ytm, origin=origin, adopted=adopted,
                                                       description=description, account_id=account_id)

    def is_quarantined_playlist(self, ytm, *, account_id=None):
        return self.repository.is_quarantined_playlist(ytm, account_id=account_id)

    def quarantined_playlist_scope_ids(self):
        return self.repository.quarantined_playlist_scope_ids()

    @finalizer
    def upsert_playlist(self, account_id, provider_playlist_id, title, track_count, content_hash, now,
                        thumbnail=None, *, created_at=None):
        return self.repository.upsert_playlist(account_id, provider_playlist_id, title, track_count, content_hash, now,
                                               thumbnail, created_at=created_at)

    @finalizer
    def set_playlist_tracks(self, playlist_id, track_ids):
        with self.guard():
            before = self.snapshot(playlist_id)
            result = self.repository.set_playlist_tracks(playlist_id, track_ids)
            self.changed(before, playlist_id)
            if result:
                self.forgotten(playlist_id)
            return result

    def playlist_revision(self, account_id, provider_playlist_id):
        return self.repository.playlist_revision(account_id, provider_playlist_id)

    def playlist_revisions(self, account_id):
        return self.repository.playlist_revisions(account_id)

    def get_playlist_track_ids(self, playlist_id):
        return self.repository.get_playlist_track_ids(playlist_id)

    def playlist_ids_for_video(self, video_id):
        return self.repository.playlist_ids_for_video(video_id)

    @finalizer
    def set_playlist_title(self, playlist_id, title, now):
        with self.guard():
            before = self.snapshot(playlist_id)
            result = self.repository.set_playlist_title(playlist_id, title, now)
            self.changed(before, playlist_id)
            if result:
                self.forgotten(playlist_id)
            return result

    @finalizer
    def set_playlist_track_count(self, playlist_id, count, now):
        return self.repository.set_playlist_track_count(playlist_id, count, now)

    @finalizer
    def remove_playlist(self, playlist_id, *, require_empty=False, expected_revision=None,
                        expected_local_revision=None):
        with self.guard():
            before = self.snapshot(playlist_id)
            result = self.repository.remove_playlist(playlist_id, require_empty=require_empty,
                expected_revision=expected_revision, expected_local_revision=expected_local_revision)
            self.changed(before, playlist_id)
            if result:
                self.forgotten(playlist_id)
            return result

    def get_playlists(self):
        return self.repository.get_playlists()

    def get_quarantined_playlists(self):
        return self.repository.get_playlists(quarantined_only=True)

    @finalizer
    def ensure_playlist_thumbnail(self, playlist_id):
        return self.repository.ensure_playlist_thumbnail(playlist_id)

    def home_preview(self, playlist_id):
        return self.repository.home_preview(playlist_id)

    def home_preview_ids(self, playlist_ids):
        return self.repository.home_preview_ids(playlist_ids)

    def get_playlist(self, playlist_id):
        return self.repository.get_playlist(playlist_id)

    def get_playlist_for_account(self, account_id, provider_playlist_id):
        return self.repository.get_playlist_for_account(account_id, provider_playlist_id)

    def get_playlist_by_provider_id(self, provider_playlist_id):
        return self.repository.get_playlist_by_provider_id(provider_playlist_id)

    def get_playlist_track_keys(self, playlist_id):
        return self.repository.get_playlist_track_keys(playlist_id)

    def get_playlists_track_keys(self, playlist_ids):
        return self.repository.get_playlists_track_keys(playlist_ids)

    def get_playlist_tracks_with_meta(self, playlist_id):
        return self.repository.get_playlist_tracks_with_meta(playlist_id)

    def version_groups_for_keys(self, identity_keys):
        return self.repository.version_groups_for_keys(identity_keys)

    @finalizer
    def set_playlist_group(self, ytm, name, *, account_id=None):
        return self.repository.set_playlist_group(ytm, (name or '').strip(), account_id=account_id)

    @finalizer
    def hide_playlist(self, ytm, *, account_id=None):
        return self.repository.hide_playlist(ytm, account_id=account_id)

    def unhide_playlist(self, ytm, *, account_id=None):
        return self.repository.unhide_playlist(ytm, account_id=account_id)

    def get_hidden_playlists(self):
        return self.repository.get_hidden_playlists()

    def get_playlist_groups(self):
        return self.repository.get_playlist_groups()
