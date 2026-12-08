"""Playlist policy, ordered local edits, and provider mirror reconciliation."""
import json
import logging
import threading
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from uuid import uuid4

from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.core.domain_lock import DomainLock
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.library.playlist_mutation import restore_playlist_sequence
from yt_playlist.library.playback_sources import playlist_sources
from yt_playlist.library.playlist_snapshot import (
    absence_after_missing_detail, http_status, playlist_if_present, validate_playlist)
from yt_playlist.util.music_catalog import source_fields
from yt_playlist.util.retry import with_retry
from yt_playlist.util.thumbnails import best_thumb
from yt_playlist.util.version_policy import VersionSelection
from yt_playlist.library.playlist_metadata import (
    GENERATED_DESCRIPTION, PROMOTED_DESCRIPTION, content_hash, is_generated_description)
from yt_playlist.repos.models import PlaylistMemberships
from yt_playlist.repos.base import GENERATED_GROUP


logger = logging.getLogger(__name__)
MIRROR_READBACK_WAIT_S = 2


def media_kind(video_types, *, populated):
    kinds = {'audio' if value == 'MUSIC_VIDEO_TYPE_ATV' else 'video'
             for value in video_types if value is not None}
    if len(kinds) > 1:
        return 'mixed'
    return next(iter(kinds)) if kinds else 'mix' if populated else ''


class Playlists:
    def __init__(self, repository, tracks, radio, guard, *, snapshot=lambda identity: None,
                 changed=lambda before, identity: None, watching=lambda: False,
                 wake=lambda *_args: None, require_known_remote=lambda account, remote: None,
                 library_published=None):
        self.repository, self.tracks, self.radio, self.guard = repository, tracks, radio, guard
        self.snapshot, self.changed = snapshot, changed
        self.watching = watching
        self.wake = wake
        self.require_known_remote = require_known_remote
        self.library_published = library_published
        self._mirror_locks = defaultdict(lambda: DomainLock('playlist mirror'))
        self._mirroring = set()
        self._creating = {}

    @contextmanager
    def hold_mirror(self, playlist_id):
        """Keep mirror reconciliation out of a copy's undo operation."""
        with self._mirror_locks[playlist_id]:
            yield

    def mirror_state(self, playlist_id):
        return self.repository.mirror_state(playlist_id)

    @staticmethod
    def _mirror_projection(state):
        """Mirror the same recording sources that playback will resolve."""
        projected = []
        on_air = {member['occurrence_id']: member for member in state.get('on_air_members', ())}
        for item in state['entries']:
            if member := on_air.get(item['id']):
                video = next((source['video_id'] for source in playlist_sources(member)
                              if source['source_type'] == 'youtube' and source['video_id']
                              and source['source_available'] != 0), None)
            elif item['source_type'] == 'youtube' and item['available'] != 0:
                video = item['video_id']
            else:
                video = item['exact_video']
            if video:
                projected.append({'local_id': item['id'], 'video_id': video})
        return projected

    @staticmethod
    def _mirror_requirements(state, projected, *, exact=False):
        entries = {item['id']: item for item in state['entries']}
        if exact:
            return [{
                'recordingId': entries[item['local_id']]['recording_id'],
                'videoId': item['video_id'],
                'videoIds': list(dict.fromkeys([item['video_id'], *entries[item['local_id']]['youtube_ids']])),
            } for item in projected]
        requirements = {}
        for item in projected:
            entry = entries[item['local_id']]
            requirements.setdefault(entry['recording_id'], {
                'recordingId': entry['recording_id'], 'videoId': item['video_id'],
                'videoIds': list(dict.fromkeys([item['video_id'], *entry['youtube_ids']])),
            })
        return list(requirements.values())

    def playback_plan(self, playlist_id):
        """A confirmed mirror can play natively only while it represents the local order."""
        state = self.repository.mirror_state(playlist_id)
        if state is None:
            playlist = self.repository.get_playlist(playlist_id)
            return {'kind': 'provider', 'provider_id': playlist.provider_playlist_id} if playlist and playlist.provider_playlist_id else {'kind': 'local'}
        baseline = json.loads(state['mirror_baseline']) if state['mirror_baseline'] else None
        projected = self._mirror_projection(state)
        all_mirrored = len(projected) == len(state['entries'])
        # A mirror may contain the same recording while an occurrence deliberately
        # requests its local file or a particular YouTube source. Dispatch those locally.
        explicit_source = any(item['source_pin_id'] is not None or
                              item['playback_source_policy'] == 'local'
                              for item in state['entries'])
        matching = bool(projected and baseline and state['provider_playlist_id'] and all_mirrored
                        and not explicit_source and not state['mirror_attempt']
                        and baseline.get('local_revision') == state['local_revision']
                        and [(item['local_id'], item['video_id']) for item in baseline.get('items', ())]
                        == [(item['local_id'], item['video_id']) for item in projected])
        plan = ({'kind': 'provider', 'provider_id': state['provider_playlist_id'],
                 'first_video_id': projected[0]['video_id']} if matching
                else {'kind': 'local'})
        return plan

    def occurrence_playback_context(self, playlist_id, occurrence_id, video_id, *, allow_pending_append=False,
                                    state=None):
        """Locate one selected source in the confirmed YouTube queue.

        A partial mirror is useful context for an app-owned player, even though
        it cannot replace the complete local queue (see playback_plan).
        """
        state = self.repository.mirror_state(playlist_id) if state is None else state
        if not state or not state['provider_playlist_id']:
            return None
        baseline = json.loads(state['mirror_baseline']) if state['mirror_baseline'] else None
        projected = self._mirror_projection(state)
        attempt = json.loads(state['mirror_attempt']) if state['mirror_attempt'] else None
        if not baseline:
            # A just-created seed playlist, a one-way published queue, or an
            # observed prefix is addressable by the provider ID without waiting
            # on YouTube readback.
            prefixes = []
            if attempt and attempt.get('kind') != 'conflict':
                if attempt.get('kind') == 'create' and attempt.get('videos'):
                    prefixes.append(attempt['videos'])
                elif attempt.get('kind') == 'update' and attempt.get('observed'):
                    prefixes.append(attempt['observed'])
                if attempt.get('published_videos'):
                    prefixes.append(attempt['published_videos'])
            confirmed_prefix = max(
                (prefix for prefix in prefixes
                 if [item['video_id'] for item in projected[:len(prefix)]] == prefix),
                key=len, default=None)
            if confirmed_prefix:
                for index, item in enumerate(projected[:len(confirmed_prefix)]):
                    if item['local_id'] == occurrence_id and item['video_id'] == video_id:
                        return {'provider_id': state['provider_playlist_id'], 'index': index}
            return None
        confirmed = [(item['local_id'], item['video_id']) for item in baseline.get('items', ())]
        desired = [(item['local_id'], item['video_id']) for item in projected]
        matching = (not attempt and baseline.get('local_revision') == state['local_revision']
                    and confirmed == desired)
        # An appended tail cannot move an already confirmed occurrence. Keep
        # its playlist context while YouTube indexes the new tail; a removal,
        # reorder, source replacement or remote conflict cannot use this rule.
        published = (attempt.get('published_videos')
                     if attempt and attempt.get('kind') != 'conflict' else None)
        published_append = (
            bool(allow_pending_append and published and confirmed == desired[:len(confirmed)]
                 and len(published) >= len(confirmed)
                 and [item['video_id'] for item in projected[:len(published)]] == published))
        append_only = (allow_pending_append and confirmed == desired[:len(confirmed)]
                       and (not attempt or attempt.get('kind') == 'update'
                            and attempt.get('videos', [])[:len(confirmed)] == [video for _, video in confirmed]
                            or published_append))
        if not matching and not append_only:
            return None
        addressable = projected[:len(published)] if published_append else baseline['items']
        for index, item in enumerate(addressable):
            if item['local_id'] == occurrence_id and item['video_id'] == video_id:
                return {'provider_id': state['provider_playlist_id'], 'index': index}
        return None

    def transfer_projection(self, playlist_id):
        """Only exact, playable occurrences may enter a cross-account copy."""
        state = self.repository.mirror_state(playlist_id)
        if state is None:
            raise ValueError('Transfer source is not an ordinary playlist')
        return self._mirror_projection(state), len(state['entries'])

    def native_playback_occurrence(self, playlist_id, provider_id, video_id, *, index=None, account_id=None,
                                   playing=None):
        """Match actual output to saved identity independently of mirror replies."""
        state = self.repository.mirror_state(playlist_id)
        if (not state or state['provider_playlist_id'] != provider_id
                or account_id is not None and state['account_id'] != account_id):
            return None
        items = json.loads(state['mirror_baseline']).get('items', []) if state['mirror_baseline'] else []
        candidates = [item for item in items if item['video_id'] == video_id]
        # Music's selected queue slot can lag the actual player. A unique
        # saved source is already unambiguous; repeats still need the slot.
        if len(candidates) > 1:
            candidates = [item for position, item in enumerate(items)
                          if item['video_id'] == video_id and position == index]
        if len(candidates) == 1:
            occurrence_id = candidates[0]['local_id']
            if self.occurrence_playback_context(playlist_id, occurrence_id, video_id,
                                                allow_pending_append=True, state=state) is not None:
                return occurrence_id
        # Provider confirmation cannot veto a song independently observed in
        # this account/playlist. A unique exact saved source identifies its
        # occurrence while publication is pending. Repeats still need the
        # confirmed ordering above; a stale native index cannot disambiguate.
        desired = [item for item in self._mirror_projection(state) if item['video_id'] == video_id]
        if len(desired) == 1:
            return desired[0]['local_id']
        if playing is not None:
            return self.observed_playback_occurrence(playlist_id, playing, account_id=account_id)
        return None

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

    @staticmethod
    def _remote_items(detail):
        return [{'video_id': track.get('playlistVideoId') or track['videoId'],
                 'handle': track.get('setVideoId')}
                for track in detail['tracks']]

    def accept_confirmed_remote_edit(self, playlist_id, detail):
        """Publish a verified explicit remote edit, retaining unmirrored local songs."""
        detail = validate_playlist(detail)
        with self._mirror_locks[playlist_id]:
            state = self.repository.mirror_state(playlist_id)
            if state is None:
                raise ValueError('Playlist mirror is unavailable')
            projected = self._mirror_projection(state)
            by_id = {item['local_id']: item for item in projected}
            baseline = json.loads(state['mirror_baseline']) if state['mirror_baseline'] else {'items': []}
            by_handle = {item['handle']: item for item in baseline['items']
                         if item['handle'] and item['local_id'] in by_id}
            remaining = list(projected)
            matched = []
            for item, track in zip(self._remote_items(detail), detail['tracks']):
                prior = by_handle.get(item['handle']) if item['handle'] else None
                candidate = by_id.get(prior['local_id']) if prior else None
                if candidate not in remaining or candidate['video_id'] != item['video_id']:
                    candidate = next((old for old in remaining
                                      if old['video_id'] == item['video_id']), None)
                if candidate is not None:
                    remaining.remove(candidate)
                else:
                    self._observe_video(track, video=item['video_id'])
                matched.append({**item, 'local_id': candidate['local_id'] if candidate else None})
            before = self.snapshot(playlist_id) if self.watching() else None
            if not self.repository.import_remote_projection(playlist_id, state['local_revision'],
                    state['mirror_baseline'], matched, title=detail.get('title') or state['title'],
                    replace_projected_ids=by_id):
                raise ValueError('Playlist changed while publishing the confirmed edit')
            self.changed(before, playlist_id)

    @staticmethod
    def _confirmed_baseline(state, projected, remote, *, title=None, detail=None):
        if [item['video_id'] for item in remote] != [item['video_id'] for item in projected]:
            raise ValueError('Mirror readback differs from the local projection')
        baseline = json.loads(state['mirror_baseline']) if state['mirror_baseline'] else {}
        # Undo must compare with the first complete readback, even after a later
        # worker pass observes an independently changed title or occurrence.
        initial = baseline.get('initial_post')
        if initial is None and detail is not None:
            from yt_playlist.library.undo_conflicts import playlist_state
            initial = {**playlist_state(detail), 'revision': state['local_revision']}
        return {'title': state['title'] if title is None else title,
                'items': [{**remote_item, 'local_id': item['local_id']}
                          for item, remote_item in zip(projected, remote)],
                'local_revision': state['local_revision'], 'confirmed_at': time.time(),
                'initial_post': initial}

    @staticmethod
    def _adopt_marked_create(client, title, marker):
        listing = with_retry(lambda: client.get_library_playlists(limit=None))
        if not isinstance(listing, list):
            raise ValueError('YouTube playlist listing is incomplete')
        matches = []
        for row in listing:
            remote = row.get('playlistId') if isinstance(row, dict) else None
            if not remote:
                continue
            description = row.get('description') or ''
            if marker in description:
                matches.append(remote)
            elif not description and row.get('title') in (None, title):
                detail = with_retry(lambda remote=remote: client.get_playlist(remote, limit=None))
                if marker in (detail.get('description') or ''):
                    matches.append(remote)
        if len(matches) > 1:
            raise ValueError('More than one playlist has this mirror creation marker')
        return matches[0] if matches else None

    def reconcile_mirror(self, playlist_id, clients, *, observe_only=False,
                         movable_video_ids=None, defer_uncertain=False):
        """Read remote state before any write; one playlist is one bounded worker unit."""
        with self._mirror_locks[playlist_id]:
            # A handoff can admit a newer local edit while this mirror awaits
            # YouTube. Keep that edit, but leave its remote repair to the current
            # attempt's readback and the next turn. Never nest a second writer
            # against an already-dispatched, possibly unconfirmed mutation.
            if playlist_id in self._mirroring:
                return 'pending_update'
            self._mirroring.add(playlist_id)
        try:
            return self._reconcile_mirror(playlist_id, clients, observe_only=observe_only,
                                          movable_video_ids=movable_video_ids,
                                          defer_uncertain=defer_uncertain)
        finally:
            with self._mirror_locks[playlist_id]:
                self._mirroring.remove(playlist_id)

    def publish_membership(self, playlist_id, clients):
        """Send the saved playlist's desired membership to the extension, one way.

        No provider read, baseline, attempt or outcome belongs here. The
        extension owns presence checks, duplicate prevention, retries and
        restart recovery; the app never waits for or compares YouTube's copy.
        Returns False only when nothing could be sent (no provider copy could
        be created, no account, or no projected song).
        """
        state = self.repository.mirror_state(playlist_id)
        if state is None:
            return False
        if not state['provider_playlist_id']:
            # No provider copy exists yet (the first-song create was slow or
            # failed). Creating it is one write; nothing waits on its readback.
            if state['device_generated'] and not state['mirror_attempt']:
                self.create_first_mirror(playlist_id, clients)
                state = self.repository.mirror_state(playlist_id)
                if state is None:
                    return False
            if not state['provider_playlist_id']:
                self.reconcile_mirror(playlist_id, clients)
                state = self.repository.mirror_state(playlist_id)
                if state is None or not state['provider_playlist_id']:
                    return False
        if state['account_id'] is None:
            return False
        projected = self._mirror_projection(state)
        client = clients.get(state['account_id'])
        if not projected or client is None:
            return False
        exact = bool(state['device_generated'])
        client.ensure_playlist_items(state['provider_playlist_id'],
                                     self._mirror_requirements(state, projected, exact=exact),
                                     exact=exact)
        videos = [item['video_id'] for item in projected]
        with self._mirror_locks[playlist_id]:
            if playlist_id in self._mirroring:
                owned = False
            else:
                self._mirroring.add(playlist_id)
                owned = True
        if owned:
            try:
                latest = self.repository.mirror_state(playlist_id)
                if latest is not None and latest['local_revision'] == state['local_revision']:
                    baseline = json.loads(latest['mirror_baseline']) if latest['mirror_baseline'] else None
                    attempt = json.loads(latest['mirror_attempt']) if latest['mirror_attempt'] else None
                    baseline_matches = (
                        baseline is not None and attempt is None
                        and baseline.get('local_revision') == latest['local_revision']
                        and [(item['local_id'], item['video_id']) for item in baseline.get('items', ())]
                        == [(item['local_id'], item['video_id']) for item in projected])
                    if not baseline_matches and (
                            attempt is None
                            or attempt.get('kind') == 'published'
                            or (attempt.get('kind') == 'create' and latest['provider_playlist_id'])):
                        updated = ({**attempt, 'published_videos': videos}
                                   if attempt is not None else
                                   {'kind': 'published', 'local_revision': latest['local_revision'],
                                    'published_videos': videos})
                        self.repository.set_mirror_attempt(playlist_id, latest['local_revision'], updated)
            finally:
                with self._mirror_locks[playlist_id]:
                    self._mirroring.remove(playlist_id)
        return (state['provider_playlist_id'], state['local_revision'])

    def create_first_mirror(self, playlist_id, clients, *, first=None, write=None):
        """Create the provider playlist holding exactly the first saved song.

        This is the one bounded wait of a playlist-first launch (On Air seed,
        Mix Tape, saved-playlist Play): it returns the playlist ID so the first
        navigation opens the playlist instead of a one-song Mix. There is no
        readback or confirmation loop here. The saved create marker lets the
        ordinary mirror pass adopt a lost response without a second create,
        and every later song is delivered by one-way extension commands.
        `first` is an optional (occurrence_id, video_id) that must be the
        playlist's first projected song. Returns None when no safe create can
        start, including any playlist that already has a provider copy.
        """
        def persist(target, *args, **kwargs):
            return write(target, *args, **kwargs) if write is not None else target(*args, **kwargs)

        with self._mirror_locks[playlist_id]:
            if playlist_id in self._mirroring:
                owned = False
                in_flight = self._creating.get(playlist_id)
            else:
                owned = True
                in_flight = None
                self._mirroring.add(playlist_id)
                created_event = threading.Event()
                self._creating[playlist_id] = created_event
        if not owned:
            if in_flight is not None:
                in_flight.wait(timeout=2.0)
                state = self.repository.mirror_state(playlist_id)
                if state is not None and state['provider_playlist_id']:
                    projected = self._mirror_projection(state)
                    if projected and (first is None or (
                            projected[0]['local_id'], projected[0]['video_id']) == tuple(first)):
                        return {'provider_id': state['provider_playlist_id'], 'index': 0}
            return None
        try:
            state = self.repository.mirror_state(playlist_id)
            for _ in range(3):
                if state is None or not state['device_generated']:
                    return None
                if state['provider_playlist_id']:
                    projected = self._mirror_projection(state)
                    if projected and (first is None or (
                            projected[0]['local_id'], projected[0]['video_id']) == tuple(first)):
                        return {'provider_id': state['provider_playlist_id'], 'index': 0}
                    return None
                if state['mirror_attempt']:
                    return None
                projected = self._mirror_projection(state)
                if not projected or first is not None and (
                        projected[0]['local_id'], projected[0]['video_id']) != tuple(first):
                    return None
                account = state['account_id'] or self.repository.preferred_mirror_account(clients)
                if account is None:
                    return None
                if state['account_id'] is None:
                    if not persist(self.repository.choose_mirror_account, playlist_id, account):
                        return None
                    state = self.repository.mirror_state(playlist_id)
                    if state is None:
                        return None
                client = clients.get(account)
                if client is None:
                    return None
                marker = 'TuneConsole mirror ' + uuid4().hex
                videos = [projected[0]['video_id']]
                attempt = {'kind': 'create', 'marker': marker, 'title': state['title'], 'videos': videos,
                           'local_revision': state['local_revision'], 'started_at': time.time()}
                if persist(self.repository.set_mirror_attempt, playlist_id, state['local_revision'], attempt,
                           require_unlinked=True):
                    break
                state = self.repository.mirror_state(playlist_id)
            else:
                return None
            description = GENERATED_DESCRIPTION + '\n' + marker
            try:
                remote_id = client.create_playlist(state['title'], description, video_ids=videos)
            except Exception as exc:
                if http_status(exc) in (400, 401, 403):
                    persist(self.repository.clear_rejected_mirror_create, playlist_id, marker)
                raise
            if not remote_id or not persist(self.repository.link_mirror, playlist_id, account, remote_id, marker):
                return None
            return {'provider_id': remote_id, 'index': 0}
        finally:
            with self._mirror_locks[playlist_id]:
                self._mirroring.remove(playlist_id)
                done = self._creating.pop(playlist_id, None)
            if done is not None:
                done.set()

    def create_provisional_mirror(self, clients, title, video_id):
        """Create a provider playlist holding one song before its local save exists.

        A Mix Tape card must start from its playlist within a second or two,
        but its local save is slower. This is the same single bounded create as
        create_first_mirror, made for the first song and the mix name; the later
        local save adopts it (adopt_provisional_mirror). No readback happens.
        """
        account = self.repository.preferred_mirror_account(clients)
        client = clients.get(account) if account is not None else None
        if client is None:
            return None
        marker = 'TuneConsole mirror ' + uuid4().hex
        remote_id = client.create_playlist(title, GENERATED_DESCRIPTION + '\n' + marker, video_ids=[video_id])
        if not remote_id:
            return None
        return {'account_id': account, 'provider_id': remote_id, 'marker': marker,
                'video_id': video_id, 'title': title}

    def adopt_provisional_mirror(self, playlist_id, provisional):
        """Attach a provisional playlist to the local playlist saved from the same mix.

        Only when the saved playlist's first song is the one created and it has
        no provider copy yet. The ordinary mirror pass then appends every other
        saved song to this same provider playlist; a mismatch simply leaves the
        normal create path in charge.
        """
        with self._mirror_locks[playlist_id]:
            if playlist_id in self._mirroring:
                return False
            self._mirroring.add(playlist_id)
        try:
            state = self.repository.mirror_state(playlist_id)
            if (state is None or state['provider_playlist_id'] or state['mirror_attempt']
                    or not state['device_generated']):
                return False
            projected = self._mirror_projection(state)
            if not projected or projected[0]['video_id'] != provisional['video_id']:
                return False
            account = provisional['account_id']
            if state['account_id'] is None:
                if not self.repository.choose_mirror_account(playlist_id, account):
                    return False
                state = self.repository.mirror_state(playlist_id)
            elif state['account_id'] != account:
                return False
            attempt = {'kind': 'create', 'marker': provisional['marker'], 'title': provisional['title'],
                       'videos': [provisional['video_id']], 'local_revision': state['local_revision'],
                       'started_at': time.time()}
            return bool(self.repository.set_mirror_attempt(playlist_id, state['local_revision'], attempt)
                        and self.repository.link_mirror(playlist_id, account, provisional['provider_id'],
                                                        provisional['marker']))
        finally:
            with self._mirror_locks[playlist_id]:
                self._mirroring.remove(playlist_id)

    def _same_mirror_target(self, playlist_id, state):
        current = self.repository.mirror_state(playlist_id)
        return current is not None and all(current[key] == state[key] for key in (
            'account_id', 'provider_playlist_id', 'local_revision', 'mirror_attempt', 'mirror_baseline'))

    def _reconcile_mirror(self, playlist_id, clients, *, observe_only=False,
                          movable_video_ids=None, defer_uncertain=False):
        state = self.repository.mirror_state(playlist_id)
        if state is None:
            return 'missing'
        projected = self._mirror_projection(state)
        if not projected and not state['provider_playlist_id']:
            return 'local_only'
        account = state['account_id']
        if account is None:
            account = self.repository.preferred_mirror_account(clients)
            if account is None or not self.repository.choose_mirror_account(playlist_id, account):
                return 'waiting_for_account'
            state = self.repository.mirror_state(playlist_id)
        client = clients.get(account)
        if client is None:
            return 'waiting_for_account'
        attempt = json.loads(state['mirror_attempt']) if state['mirror_attempt'] else None
        if attempt and attempt.get('kind') == 'transfer_create':
            return 'pending_transfer'
        remote_id = state['provider_playlist_id']
        if remote_id is not None:
            # An unfinished deletion belongs to its existing recovery action.
            # The mirror worker must not recreate or modify that same copy.
            try:
                self.require_known_remote(account, remote_id)
            except ValueError as exc:
                from yt_playlist.controllers.actions import UncertainRemoteOutcomeError
                if not defer_uncertain or (
                    not isinstance(exc, UncertainRemoteOutcomeError)
                    and 'prior remote outcome is unknown' not in str(exc)
                ):
                    raise
                logger.info(
                    'Playlist mirror deferred pending remote recovery: playlist=%s account=%s remote=%s action=%s',
                    playlist_id, account, remote_id, getattr(exc, 'action_id', None),
                )
                return 'pending_recovery'
        if remote_id is None:
            if attempt is not None:
                if attempt.get('kind') not in ('create', 'radio_launch'):
                    return 'pending'
                remote_id = self._adopt_marked_create(client, state['title'], attempt['marker'])
                if remote_id is None:
                    return 'pending_create'
            else:
                if observe_only:
                    return 'pending_create'
                marker = 'TuneConsole mirror ' + uuid4().hex
                attempt = {'kind': 'create', 'marker': marker, 'title': state['title'],
                           'local_revision': state['local_revision'], 'started_at': time.time()}
                create_videos = ([projected[0]['video_id']]
                                 if state['on_air'] and len(projected) == 1 else [])
                if create_videos:
                    attempt['videos'] = create_videos
                if not self.repository.set_mirror_attempt(playlist_id, state['local_revision'], attempt,
                                                          require_unlinked=True):
                    return 'changed'
                # A lost acknowledgement leaves the marker saved; the next pass
                # searches for it and never blindly creates a second playlist.
                try:
                    description = (GENERATED_DESCRIPTION + '\n' + marker
                                   if state['device_generated'] else marker)
                    # A new On Air seed needs one create and one complete
                    # readback, without an empty read and separate append.
                    options = {'video_ids': create_videos} if create_videos else {}
                    remote_id = client.create_playlist(state['title'], description, **options)
                except Exception as exc:
                    if http_status(exc) in (400, 401, 403):
                        self.repository.clear_rejected_mirror_create(playlist_id, marker)
                    raise
            if not remote_id or not self.repository.link_mirror(playlist_id, account, remote_id, attempt['marker']):
                return 'pending_create'
            state = self.repository.mirror_state(playlist_id)
            projected = self._mirror_projection(state)
        detail = with_retry(lambda: playlist_if_present(client, remote_id))
        if not self._same_mirror_target(playlist_id, state):
            return 'changed'
        if detail is None:
            if state['scope_kind'] == 'app' and not state['mirror_baseline']:
                # A newly created playlist can return 404 until YouTube indexes
                # it. Its saved ID and create attempt must survive that read;
                # only a previously confirmed mirror can be treated as removed.
                return 'pending_create'
            absent, detail = with_retry(lambda: absence_after_missing_detail(client, remote_id))
            if not self._same_mirror_target(playlist_id, state):
                return 'changed'
            if not absent and detail is None:
                return 'pending_remote'
        if detail is None:
            # Both independent reads missed a mirror absent from the library.
            # Preserve local order and permit an app-owned mirror to be recreated.
            if state['scope_kind'] == 'app':
                return ('remote_removed' if self.repository.retire_mirror(playlist_id, remote_id)
                        else 'changed')
            self.repository.set_mirror_attempt(playlist_id, state['local_revision'],
                {'kind': 'conflict', 'reason': 'missing_remote', 'observed_at': time.time()})
            return 'missing_remote'
        remote = self._remote_items(detail)
        if (attempt and attempt.get('kind') == 'create' and attempt.get('videos')
                and [item['video_id'] for item in remote][:len(attempt['videos'])] != attempt['videos']):
            # Creation already included these songs. An unindexed response is
            # not permission to append them a second time. Songs the extension
            # appended after them are expected and never hold this back.
            return 'pending_create'
        if state['device_generated']:
            # TuneConsole owns generated queues. A saved interrupted update or
            # remote edit is work to repair from this read, never a conflict to
            # ask the listener to resolve. Always use the current local order.
            return self._repair_mirror(playlist_id, client, state, projected, detail,
                observe_only=observe_only, movable_video_ids=movable_video_ids)
        if attempt and attempt.get('kind') == 'conflict':
            # A stale read or a substituted Music video can leave an already
            # correct native queue marked conflicted. Recover by observation;
            # never replay that uncertain write or overwrite a different queue.
            if ([item['video_id'] for item in remote] == [item['video_id'] for item in projected]
                    and (detail.get('title') or state['title']) == state['title']):
                return ('confirmed' if self.repository.confirm_mirror(playlist_id,
                    self._confirmed_baseline(state, projected, remote, detail=detail)) else 'changed')
            return 'conflict'
        baseline = json.loads(state['mirror_baseline']) if state['mirror_baseline'] else None
        if baseline is None:
            if remote:
                # An unobserved first state of a user playlist cannot justify
                # removing songs. Generated queues use their saved order above.
                self.repository.set_mirror_attempt(playlist_id, state['local_revision'],
                    {'kind': 'conflict', 'reason': 'unconfirmed_initial_remote', 'observed_at': time.time()})
                return 'conflict'
            if baseline is None:
                if observe_only:
                    return 'pending_create'
                baseline = {'title': detail.get('title') or state['title'], 'items': [],
                            'local_revision': state['local_revision'], 'confirmed_at': time.time()}
                if not self.repository.confirm_mirror(playlist_id, baseline,
                        attempt_marker=attempt['marker'] if attempt and attempt['kind'] in ('create', 'radio_launch') else None):
                    return 'changed'
                state = self.repository.mirror_state(playlist_id)
                attempt = None
        before = [(item['video_id'], item['handle']) for item in baseline['items']]
        observed = [(item['video_id'], item['handle']) for item in remote]
        # A later read can fill handles omitted from the first confirmed read.
        # That alone is not a competing playlist edit.
        remote_changed = ([video for video, _ in observed] != [video for video, _ in before]
                          or any(old_handle and old_handle != new_handle
                                 for (_, old_handle), (_, new_handle) in zip(before, observed)))
        desired = [item['video_id'] for item in projected]
        remote_videos = [item['video_id'] for item in remote]
        partial_append = False
        retry_order = False
        if attempt and attempt.get('kind') == 'published':
            if observed != before:
                partial_append = (attempt.get('local_revision') == state['local_revision']
                    and desired[:len(before)] == [item[0] for item in before]
                    and observed[:len(before)] == before
                    and not (Counter(remote_videos) - Counter(desired)))
        if attempt and attempt.get('kind') == 'update':
            if attempt['local_revision'] != state['local_revision']:
                # A newer local edit replaces the browser's remaining positive
                # requirements; already completed additions remain useful work.
                return self._repair_mirror(playlist_id, client, state, projected, detail,
                    observe_only=observe_only, movable_video_ids=movable_video_ids)
            if remote_videos == attempt['videos'] and detail.get('title') == attempt['title']:
                confirmed = self._confirmed_baseline(state, projected, remote, detail=detail)
                return ('confirmed' if self.repository.confirm_mirror(
                    playlist_id, confirmed, attempt_marker=attempt['marker']) else 'changed')
            elif observed != before:
                # Membership arrives once per recording, so historical repeats
                # can leave a gap before the ordered restoration finishes.
                # Keep the prior baseline intact and accept only intended
                # additions; unrelated remote edits still need resolution.
                partial_append = (attempt['local_revision'] == state['local_revision']
                    and desired[:len(before)] == [item[0] for item in before]
                    and observed[:len(before)] == before
                    and not (Counter(remote_videos) - Counter(desired)))
                if not partial_append:
                    # A read can briefly show the full set in stale order
                    # after the provider accepted a move, or carry an old track
                    # waiting for removal after one-way additions land.
                    pending_removals = Counter(attempt.get('observed') or ()) - Counter(attempt['videos'])
                    extras = Counter(remote_videos) - Counter(attempt['videos'])
                    if (attempt['local_revision'] == state['local_revision']
                            and not (Counter(attempt['videos']) - Counter(remote_videos))
                            and not (extras - pending_removals)):
                        # Every intended occurrence is present, and any excess
                        # tracks were already scheduled for removal before this
                        # attempt. A fresh complete read can finish order/removals.
                        if any(not item['handle'] for item in remote):
                            return 'pending_handles'
                        retry_order = True
                    if (not retry_order and attempt['videos'] and not pending_removals
                            and detail.get('title') == attempt['title']):
                        # One-way extension additions can finish and receive later
                        # remote additions before the mirror reads back to confirm.
                        # If every intended occurrence landed in order, confirm that
                        # baseline and let the normal remote-change path import extras.
                        cursor = iter(remote)
                        matched_remote = []
                        for video in attempt['videos']:
                            hit = next((item for item in cursor if item['video_id'] == video), None)
                            if hit is None:
                                matched_remote = None
                                break
                            matched_remote.append(hit)
                        if matched_remote is not None:
                            if any(not item['handle'] for item in remote):
                                return 'pending_handles'
                            confirmed = self._confirmed_baseline(state, projected, matched_remote, detail=detail)
                            if not self.repository.confirm_mirror(
                                    playlist_id, confirmed, attempt_marker=attempt['marker']):
                                return 'changed'
                            state = self.repository.mirror_state(playlist_id)
                            baseline = json.loads(state['mirror_baseline'])
                            before = [(item['video_id'], item['handle']) for item in baseline['items']]
                            remote_changed = True
                            attempt = None
                    if not retry_order and attempt is not None:
                        self.repository.set_mirror_attempt(playlist_id, state['local_revision'],
                            {'kind': 'conflict', 'reason': 'interrupted_update', 'observed_at': time.time()})
                        return 'conflict'
            elif time.time() - attempt['started_at'] < MIRROR_READBACK_WAIT_S:
                # An unchanged read can lag an append whose reply was lost.
                # Preserve its existing readback window before another write.
                return 'pending_update'
        remote_title = detail.get('title') or state['title']
        if (remote_title != baseline['title'] and state['title'] != baseline['title']
                and remote_title != state['title']):
            self.repository.set_mirror_attempt(playlist_id, state['local_revision'],
                {'kind': 'conflict', 'reason': 'concurrent_titles', 'observed_at': time.time()})
            return 'conflict'
        if desired and remote_videos == desired and remote_title == state['title']:
            # Radio and a local edit can advance both sides to the same order
            # before this worker sees either change. Agreement is a complete
            # readback, so retaining the older baseline would invent a conflict.
            if not observe_only and baseline['local_revision'] != state['local_revision']:
                client.ensure_playlist_items(remote_id, self._mirror_requirements(state, projected))
            if self._baseline_unchanged(state, projected, remote, remote_title):
                return 'confirmed'
            return ('confirmed' if self.repository.confirm_mirror(playlist_id,
                self._confirmed_baseline(state, projected, remote, detail=detail)) else 'changed')
        if remote_changed and not partial_append and not retry_order:
            if any(not item['handle'] for item in remote):
                return 'pending_handles'
            # Only an unchanged projected subsequence is safe to import. A local
            # reorder or replacement overlapping remote edits remains unresolved.
            if [(item['local_id'], item['video_id']) for item in projected] != [
                    (item['local_id'], item['video_id']) for item in baseline['items']]:
                self.repository.set_mirror_attempt(playlist_id, state['local_revision'],
                    {'kind': 'conflict', 'reason': 'concurrent_edits', 'observed_at': time.time()})
                return 'conflict'
            by_handle = {item['handle']: item for item in baseline['items'] if item['handle']}
            remaining = list(baseline['items'])
            matched = []
            for item in remote:
                prior = by_handle.get(item['handle'])
                if prior is None:
                    prior = next((old for old in remaining if old['video_id'] == item['video_id']), None)
                if prior is not None:
                    if prior['video_id'] != item['video_id'] or prior not in remaining:
                        return 'pending_handles'
                    remaining.remove(prior)
                    matched.append({**item, 'local_id': prior['local_id']})
                else:
                    matched.append({**item, 'local_id': None})
            for item, track in zip(matched, detail['tracks']):
                if item['local_id'] is not None:
                    continue
                self._observe_video(track, video=item['video_id'])
            before_local = self.snapshot(playlist_id) if self.watching() else None
            merged_title = remote_title if state['title'] == baseline['title'] else state['title']
            if not self.repository.import_remote_projection(playlist_id, state['local_revision'],
                    state['mirror_baseline'], matched, title=merged_title):
                return 'changed'
            self.changed(before_local, playlist_id)
            return 'imported'
        if remote_title != baseline['title'] and state['title'] == baseline['title']:
            if not self.repository.import_remote_projection(playlist_id, state['local_revision'],
                    state['mirror_baseline'], [{**item} for item in baseline['items']], title=remote_title):
                return 'changed'
            return 'imported'
        return self._repair_mirror(playlist_id, client, state, projected, detail,
            observe_only=observe_only, movable_video_ids=movable_video_ids)

    @staticmethod
    def _baseline_unchanged(state, projected, remote, remote_title):
        if state['mirror_attempt'] is not None or not state['mirror_baseline']:
            return False
        baseline = json.loads(state['mirror_baseline'])
        if (baseline.get('local_revision') != state['local_revision']
                or baseline.get('title') != remote_title):
            return False
        saved_items = [(item.get('local_id'), item.get('video_id'), item.get('handle'))
                       for item in baseline.get('items', ())]
        observed_items = [(item['local_id'], remote_item['video_id'], remote_item.get('handle'))
                          for item, remote_item in zip(projected, remote)]
        return saved_items == observed_items

    def _repair_mirror(self, playlist_id, client, state, projected, detail, *, observe_only=False,
                       movable_video_ids=None):
        """Reconcile current provider occurrences to the saved local projection."""
        remote_id = state['provider_playlist_id']
        remote = self._remote_items(detail)
        desired = [item['video_id'] for item in projected]
        remote_videos = [item['video_id'] for item in remote]
        if desired and remote_videos == desired and detail.get('title') == state['title']:
            baseline = json.loads(state['mirror_baseline']) if state['mirror_baseline'] else None
            if (not observe_only and (baseline is None or state['mirror_attempt'] is not None
                                      or baseline.get('local_revision') != state['local_revision'])):
                exact = bool(state['device_generated'])
                client.ensure_playlist_items(remote_id, self._mirror_requirements(state, projected, exact=exact),
                                             exact=exact)
            if self._baseline_unchanged(state, projected, remote, detail.get('title')):
                return 'confirmed'
            return ('confirmed' if self.repository.confirm_mirror(playlist_id,
                self._confirmed_baseline(state, projected, remote, detail=detail)) else 'changed')
        attempt = json.loads(state['mirror_attempt']) if state['mirror_attempt'] else None
        if not projected and not observe_only:
            client.ensure_playlist_items(remote_id, [])
        if not projected and state['scope_kind'] != 'app':
            return 'local_only'
        if not projected:
            if observe_only:
                return 'pending_retirement'
            # This is an app-created mirror whose last exact match disappeared.
            # A complete read matching the last confirmed baseline permits retirement.
            if attempt is None or attempt.get('kind') != 'retire':
                attempt = {'kind': 'retire', 'marker': uuid4().hex, 'started_at': time.time()}
                if not self.repository.set_mirror_attempt(playlist_id, state['local_revision'], attempt):
                    return 'changed'
            client.delete_playlist(remote_id)
            post_delete = with_retry(lambda: playlist_if_present(client, remote_id))
            if post_delete is None:
                absent, post_delete = with_retry(lambda: absence_after_missing_detail(client, remote_id))
                if not absent and post_delete is None:
                    return 'pending_retirement'
            if post_delete is None:
                return ('retired' if self.repository.retire_mirror(playlist_id, remote_id)
                        else 'changed')
            return 'pending_retirement'
        if (remote and any(not item['handle'] for item in remote)
                and desired[:len(remote)] != remote_videos):
            # Missing occurrence handles make removals and moves ambiguous. A
            # pure append only needs the saved sequence, while other rewrites
            # require stable provider occurrence handles.
            return 'pending_handles'
        if observe_only:
            return 'pending_update'
        exact = bool(state['device_generated'])
        requirements = self._mirror_requirements(state, projected, exact=exact)
        observed = set(remote_videos)
        # Historical ordered snapshots may contain intentional occurrences.
        # Preserve that separate restoration contract; normal additions below
        # require only one source of each recording, owned by the extension.
        restoring_repeats = len(desired) != len(set(desired))
        # This complete provider read establishes the remaining work, including
        # a partially accepted earlier write. Reconcile that sequence directly.
        marker = uuid4().hex
        if not self.repository.set_mirror_attempt(playlist_id, state['local_revision'],
                {'kind': 'update', 'marker': marker, 'videos': desired, 'items': projected,
                 'observed': remote_videos, 'title': state['title'],
                 'local_revision': state['local_revision'], 'started_at': time.time()}):
            return 'changed'
        # The browser owns positive membership, duplicate prevention and
        # recovery, including playlists with historical repeated occurrences.
        # This dispatch never waits for a provider acknowledgement.
        client.ensure_playlist_items(remote_id, requirements, exact=exact)
        if any(not observed.intersection(item['videoIds']) for item in requirements):
            return 'pending_update'
        def validate_target():
            # Compare the actual destination, not catalog/listening versions.
            # No move/removal may use a superseded desired sequence.
            current = self.repository.mirror_state(playlist_id)
            attempt = json.loads(current['mirror_attempt']) if current and current['mirror_attempt'] else None
            if (current is None or current['local_revision'] != state['local_revision']
                    or current['provider_playlist_id'] != remote_id
                    or attempt is None or attempt.get('marker') != marker):
                raise ValueError('Playlist mirror target changed during repair')

        if detail.get('title') != state['title']:
            client.edit_playlist(remote_id, title=state['title'])

        result = restore_playlist_sequence(client, remote_id, desired, saved_membership=True,
                                            movable_video_ids=movable_video_ids,
                                            restore_missing=restoring_repeats and set(desired).issubset(observed),
                                            validate_target=validate_target)
        if not result.complete:
            return 'pending_update'
        confirmed_detail = validate_playlist(with_retry(
            lambda: client.get_playlist(remote_id, limit=None)))
        confirmed_remote = self._remote_items(confirmed_detail)
        if (confirmed_detail.get('title') != state['title']
                or [item['video_id'] for item in confirmed_remote] != desired):
            return 'pending_update'
        return ('confirmed' if self.repository.confirm_mirror(playlist_id,
            self._confirmed_baseline(state, projected, confirmed_remote, detail=confirmed_detail), attempt_marker=marker)
            else 'changed')

    def device_playlist(self, playlist_id):
        return self.repository.device_playlist(playlist_id)

    def device_playlist_entry(self, playlist_id, occurrence):
        return self.repository.device_playlist_entry(playlist_id, occurrence)

    def _observe_video(self, track, *, video=None):
        """Keep supplied source evidence for every playlist ingestion path."""
        video = video or track.get('video_id') or track.get('videoId')
        if not video:
            raise ValueError('A selected YouTube source needs its video ID')
        artist = track.get('artist') or ''
        if not artist and (track.get('credits') or track.get('artists')):
            artist = ', '.join(person.get('name') or '' for person in track.get('credits') or track['artists']
                               if isinstance(person, dict))
        return self.tracks.upsert_track(video, track.get('title') or '', artist, **source_fields(track),
            thumbnail=track.get('thumbnail') or best_thumb(track.get('thumbnails')), library=False)

    def _video_entries(self, tracks):
        entries = []
        for track in tracks:
            source_id = self._observe_video(track)
            source = self.tracks.catalog_subject(source_id)
            entries.append((source_id, source['recording_id'], track.get('recording_reference')))
        return entries

    def create_video_playlist(self, title, tracks, *, account_id=None, generated=False, now=None,
                              creation_key=None):
        """Save selected YouTube sources in their exact order before mirror network work."""
        entries = self._video_entries(tracks)
        return self.create_device_playlist(title, entries, generated=generated,
                                           account_id=account_id, now=now, creation_key=creation_key)

    def recover_provider_first_playlist(self, client, account_id, remote_id, title, now):
        """Adopt a stopped older write without creating a second remote playlist."""
        detail = validate_playlist(with_retry(lambda: client.get_playlist(remote_id, limit=None)))
        remote_title = detail.get('title') or title
        tracks = detail['tracks']
        remote_items = [{'video_id': track.get('playlistVideoId') or track['videoId'],
                         'handle': track.get('setVideoId')} for track in tracks]
        existing = self.get_playlist_for_account(account_id, remote_id)
        if existing is None:
            normalized = [{**track, 'video_id': item['video_id']}
                          for track, item in zip(tracks, remote_items)]
            entries = self._video_entries(normalized)
            playlist_id = self.publish_playlist_snapshot(
                account_id, remote_id, remote_title, [entry[0] for entry in entries], now,
                expected_revision=self.playlist_revision(account_id, remote_id),
                remote_items=remote_items)
            if playlist_id is None:
                raise ValueError('Playlist destination changed during recovery')
        else:
            playlist_id = existing.id
            self.repository.seed_import_baseline(playlist_id, remote_title, remote_items)
        return playlist_id

    def save_import_selection(self, title, selected, *, new_slots, account_id, creation_key, now,
                              existing_id=None, library_origin=None):
        """Save source-slot occurrences before any provider import work."""
        ordered = [(slot, {**track, 'recording_reference': f'{creation_key}:{slot}'})
                   for slot, track in selected]
        entries = self._video_entries([track for _, track in ordered])
        return self._publish_import_selection(title, ordered, entries, new_slots=new_slots,
            account_id=account_id, creation_key=creation_key, now=now,
            existing_id=existing_id, library_origin=library_origin)

    @finalizer
    def _publish_import_selection(self, title, ordered, entries, *, new_slots, account_id,
                                  creation_key, now, existing_id, library_origin):
        playlist_id = existing_id or self.create_device_playlist(
            title, entries, account_id=account_id, creation_key=creation_key, now=now)
        self.repository.claim_import_occurrences(playlist_id, [
            (slot, entry[0], track['videoId'], entry[2], entry[1])
            for (slot, track), entry in zip(ordered, entries)], now=now,
            library_origin=library_origin)
        self.add_import_matches(playlist_id, [(slot, entry) for (slot, _), entry in zip(ordered, entries)
                                              if slot in new_slots])
        return playlist_id

    def append_video_tracks(self, playlist_id, tracks, *, after_video_id=None, suggestion=False):
        entries = self._video_entries(tracks)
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
        entries = self._video_entries(selected)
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
        for item, track in zip(self._remote_items(detail), detail['tracks']):
            prior = next((old for old in remaining if old['video_id'] == item['video_id']), None)
            if prior is not None:
                remaining.remove(prior)
                entry = by_id[prior['local_id']]
            else:
                entry = self._video_entries([track])[0]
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
            return tuple(entry[key] for key in ('track_source_id', 'recording_id',
                'recording_reference', 'playback_source_policy', 'source_pin_id'))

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

    def find_transfer_create(self, playlist_id, client, title, marker):
        state = self.repository.mirror_state(playlist_id)
        if state is not None and state['provider_playlist_id']:
            return state['provider_playlist_id']
        return self._adopt_marked_create(client, title, marker)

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
        keys = {identity: frozenset(values) for identity, values in facts['keys'].items()}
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
    def publish_confirmed_tracks(self, playlist_id, title, tracks, now, *, expected_prefix=None,
                                 destination=None, preserve_local_edits=False):
        tracks = list(tracks)
        videos = [track['video_id'] for track in tracks]
        if any(not video for video in videos):
            raise ValueError('Confirmed playlist must contain playable YouTube sources')
        if playlist_id is None and destination is None:
            raise ValueError('A destination account and playlist are required')
        prefix = list(expected_prefix) if expected_prefix is not None else None
        with self.guard():
            facts = self.repository.confirmed_facts(playlist_id, destination)
            if facts is None:
                raise ValueError('Unknown playlist')
            saved = facts['videos']
            before = self.snapshot(facts['id'])
            incremental = prefix is not None and saved == prefix and videos[:len(saved)] == prefix and not facts['unresolved']
            start = len(saved) if incremental else 0
            entries = [self._observe_video(track) for track in tracks[start:]]
            # New observations can disambiguate earlier aliases. Hash their final identities.
            keys = self.tracks.identity_keys_for_videos(videos)
            if set(keys) != set(videos):
                raise ValueError('Confirmed playlist contains an unknown YouTube source')
            result = self.repository.publish_confirmed(facts['id'], title, videos, content_hash(set(keys.values())), entries, now,
                expected_prefix=prefix, destination=destination, empty_digest=content_hash([]),
                preserve_local_edits=preserve_local_edits)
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
            if result and playlist_id not in self._mirroring:
                self._mirror_locks.pop(playlist_id, None)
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
            if result and playlist_id not in self._mirroring:
                self._mirror_locks.pop(playlist_id, None)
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
            if result and playlist_id not in self._mirroring:
                self._mirror_locks.pop(playlist_id, None)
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
