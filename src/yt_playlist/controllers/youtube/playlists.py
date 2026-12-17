"""YouTube operations on saved playlists, shared by playback, imports and sync."""
import json
import logging
import threading
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from uuid import uuid4

from yt_playlist.core.domain_lock import DomainLock
from yt_playlist.core.worker_coordinator import finalize
from yt_playlist.library.playlist_metadata import GENERATED_DESCRIPTION
from yt_playlist.controllers.youtube.playlist_mutation import restore_playlist_sequence
from yt_playlist.controllers.youtube.playlist_recordings import PlaylistRecordings, learn_playlist_sources
from yt_playlist.library.playback_sources import playlist_sources
from yt_playlist.controllers.youtube.playlist_snapshot import (
    absence_after_missing_detail, http_status, playlist_if_present, validate_playlist, remote_items)
from yt_playlist.util.retry import with_retry

logger = logging.getLogger(__name__)
MIRROR_READBACK_WAIT_S = 2


class YouTubeController:
    def __init__(self, playlists, repository, require_known_remote):
        self.playlists = playlists
        self.repository = repository
        self.require_known_remote = require_known_remote
        self._mirror_locks = defaultdict(lambda: DomainLock('playlist mirror'))
        self._mirroring = set()
        self._creating = {}
        self._saving_import_keys = set()

    @contextmanager
    def saving_import_batch(self, creation_keys):
        """Defer mirror writes for the playlists being assembled locally."""
        self._saving_import_keys.update(creation_keys)
        try:
            yield
        finally:
            self._saving_import_keys.difference_update(creation_keys)

    def forget(self, playlist_id):
        if playlist_id not in self._mirroring:
            self._mirror_locks.pop(playlist_id, None)

    @contextmanager
    def hold_mirror(self, playlist_id):
        """Keep mirror reconciliation out of a copy's undo operation."""
        with self._mirror_locks[playlist_id]:
            yield

    def mirror_header(self, playlist_id):
        return self.repository.mirror_header(playlist_id)

    def mirror_state(self, playlist_id):
        return self.repository.mirror_state(playlist_id)

    def confirmed_queue(self, playlist_id):
        """Return the last confirmed YouTube order, indexed by local occurrence."""
        state = self.repository.mirror_state(playlist_id)
        if not state or not state['mirror_baseline']:
            return None
        items = state['mirror_baseline'].get('items', [])
        return {
            'account': state['account_id'],
            'playlist': state['provider_playlist_id'],
            'ids': [item['video_id'] for item in items],
            'positions': {item['local_id']: (index, item['video_id'])
                          for index, item in enumerate(items)},
        }

    def mirror_batch(self, after=0, limit=12, *, dirty_only=False):
        return self.repository.mirror_batch(after, limit, dirty_only=dirty_only)

    @staticmethod
    def projection(state):
        """Mirror the same recording sources that playback will resolve."""
        projected = []
        overrides = {member['occurrence_id']: member for member in state.get('member_sources', ())}
        for item in state['entries']:
            if member := overrides.get(item['id']):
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
            playlist = self.playlists.get_playlist(playlist_id)
            return {'kind': 'provider', 'provider_id': playlist.provider_playlist_id} if playlist and playlist.provider_playlist_id else {'kind': 'local'}
        baseline = state['mirror_baseline']
        projected = self.projection(state)
        recordings = PlaylistRecordings(state)
        all_mirrored = len(projected) == len(state['entries'])
        matching = bool(projected and baseline and state['provider_playlist_id'] and all_mirrored
                        and not state['mirror_attempt']
                        and baseline.get('local_revision') == state['local_revision']
                        and recordings.occurrences(baseline['items']) == recordings.occurrences(projected))
        plan = ({'kind': 'provider', 'provider_id': state['provider_playlist_id'],
                 'first_video_id': baseline['items'][0]['video_id']} if matching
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
        baseline = state['mirror_baseline']
        projected = self.projection(state)
        attempt = state['mirror_attempt']
        recordings = PlaylistRecordings(state)
        desired = recordings.occurrences(projected)
        selected = (occurrence_id, recordings.identity(video_id))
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
                 if recordings.order(projected[:len(prefix)]) == list(map(recordings.identity, prefix))),
                key=len, default=None)
            if confirmed_prefix:
                for index, occurrence in enumerate(desired[:len(confirmed_prefix)]):
                    if occurrence == selected:
                        return {'provider_id': state['provider_playlist_id'], 'index': index}
            return None
        confirmed = recordings.occurrences(baseline['items'])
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
                 and recordings.order(projected[:len(published)]) == list(map(recordings.identity, published))))
        append_only = (allow_pending_append and confirmed == desired[:len(confirmed)]
                       and (not attempt or attempt.get('kind') == 'update'
                            and list(map(recordings.identity, attempt.get('videos', [])[:len(confirmed)]))
                            == [recording for _, recording in confirmed]
                            or published_append))
        if not matching and not append_only:
            return None
        addressable = desired[:len(published)] if published_append else confirmed
        for index, occurrence in enumerate(addressable):
            if occurrence == selected:
                return {'provider_id': state['provider_playlist_id'], 'index': index}
        return None

    def transfer_projection(self, playlist_id):
        """Only exact, playable occurrences may enter a cross-account copy."""
        state = self.repository.mirror_state(playlist_id)
        if state is None:
            raise ValueError('Transfer source is not an ordinary playlist')
        return self.projection(state), len(state['entries'])

    def accept_confirmed_remote_edit(self, playlist_id, detail):
        """Publish a verified explicit remote edit, retaining unmirrored local songs."""
        detail = validate_playlist(detail)
        with self._mirror_locks[playlist_id]:
            state = self.repository.mirror_state(playlist_id)
            if state is None:
                raise ValueError('Playlist mirror is unavailable')
            projected = self.projection(state)
            by_id = {item['local_id']: item for item in projected}
            baseline = state['mirror_baseline'] or {'items': []}
            by_handle = {item['handle']: item for item in baseline['items']
                         if item['handle'] and item['local_id'] in by_id}
            remaining = list(projected)
            matched = []
            for item, track in zip(remote_items(detail), detail['tracks']):
                prior = by_handle.get(item['handle']) if item['handle'] else None
                candidate = by_id.get(prior['local_id']) if prior else None
                if candidate not in remaining or candidate['video_id'] != item['video_id']:
                    candidate = next((old for old in remaining
                                      if old['video_id'] == item['video_id']), None)
                if candidate is not None:
                    remaining.remove(candidate)
                else:
                    self.playlists.observe_video(track, video=item['video_id'])
                matched.append({**item, 'local_id': candidate['local_id'] if candidate else None})
            before = self.playlists.snapshot(playlist_id) if self.playlists.watching() else None
            if not self.repository.import_remote_projection(playlist_id, state['local_revision'],
                    state['mirror_baseline'], matched, title=detail.get('title') or state['title'],
                    replace_projected_ids=by_id):
                raise ValueError('Playlist changed while publishing the confirmed edit')
            self.playlists.changed(before, playlist_id)

    @staticmethod
    def _confirmed_baseline(state, projected, remote, *, title=None, detail=None):
        if [item['video_id'] for item in remote] != [item['video_id'] for item in projected]:
            raise ValueError('Mirror readback differs from the local projection')
        baseline = state['mirror_baseline'] or {}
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
        if self._saving_import_keys and not observe_only:
            saved = self.playlists.device_playlist(playlist_id)
            if saved and any((item['recording_reference'] or '').rpartition(':')[0] in self._saving_import_keys
                             for item in saved['entries']):
                return 'pending_transfer'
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
        projected = self.projection(state)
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
                    baseline = latest['mirror_baseline']
                    attempt = latest['mirror_attempt']
                    recordings = PlaylistRecordings(latest)
                    baseline_matches = (
                        baseline is not None and attempt is None
                        and baseline.get('local_revision') == latest['local_revision']
                        and recordings.occurrences(baseline['items']) == recordings.occurrences(projected))
                    if not baseline_matches and (
                            attempt is None
                            or attempt.get('kind') == 'published'
                            or (attempt.get('kind') == 'create' and latest['provider_playlist_id'])):
                        updated = ({**attempt, 'published_videos': videos}
                                   if attempt is not None else
                                   {'kind': 'published', 'local_revision': latest['local_revision'],
                                    'published_videos': videos})
                        finalize(self.repository.set_mirror_attempt, playlist_id, latest['local_revision'], updated)
            finally:
                with self._mirror_locks[playlist_id]:
                    self._mirroring.remove(playlist_id)
        else:
            # Another mirror turn held the playlist while we dispatched; wake
            # reconciliation so this published revision is never left unrecorded.
            self.playlists.wake(playlist_id)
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
            return write(target, *args, **kwargs) if write is not None else finalize(target, *args, **kwargs)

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
                    projected = self.projection(state)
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
                    projected = self.projection(state)
                    if projected and (first is None or (
                            projected[0]['local_id'], projected[0]['video_id']) == tuple(first)):
                        return {'provider_id': state['provider_playlist_id'], 'index': 0}
                    return None
                if state['mirror_attempt']:
                    return None
                projected = self.projection(state)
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
            projected = self.projection(state)
            if not projected or projected[0]['video_id'] != provisional['video_id']:
                return False
            account = provisional['account_id']
            if state['account_id'] is None:
                if not finalize(self.repository.choose_mirror_account, playlist_id, account):
                    return False
                state = self.repository.mirror_state(playlist_id)
            elif state['account_id'] != account:
                return False
            attempt = {'kind': 'create', 'marker': provisional['marker'], 'title': provisional['title'],
                       'videos': [provisional['video_id']], 'local_revision': state['local_revision'],
                       'started_at': time.time()}
            return bool(finalize(self.repository.set_mirror_attempt, playlist_id, state['local_revision'], attempt)
                        and finalize(self.repository.link_mirror, playlist_id, account, provisional['provider_id'],
                                     provisional['marker']))
        finally:
            with self._mirror_locks[playlist_id]:
                self._mirroring.remove(playlist_id)

    def _current_mirror_target(self, state):
        current = self.repository.mirror_state(state['id'])
        if current is None or any(current[key] != state[key] for key in (
                'account_id', 'provider_playlist_id', 'local_revision', 'mirror_attempt', 'mirror_baseline')):
            return None
        return current

    def _reconcile_mirror(self, playlist_id, clients, *, observe_only=False,
                          movable_video_ids=None, defer_uncertain=False):
        state = self.repository.mirror_state(playlist_id)
        if state is None:
            return 'missing'
        projected = self.projection(state)
        if not projected and not state['provider_playlist_id']:
            return 'local_only'
        account = state['account_id']
        if account is None:
            account = self.repository.preferred_mirror_account(clients)
            if account is None or not finalize(self.repository.choose_mirror_account, playlist_id, account):
                return 'waiting_for_account'
            state = self.repository.mirror_state(playlist_id)
        client = clients.get(account)
        if client is None:
            return 'waiting_for_account'
        attempt = state['mirror_attempt']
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
                remote_id = attempt.get('prior_remote') or self._adopt_marked_create(
                    client, state['title'], attempt['marker'])
                if remote_id is None:
                    return 'pending_create'
            else:
                if observe_only:
                    return 'pending_create'
                marker = 'TuneConsole mirror ' + uuid4().hex
                attempt = {'kind': 'create', 'marker': marker, 'title': state['title'],
                           'local_revision': state['local_revision'], 'started_at': time.time()}
                create_videos = ([projected[0]['video_id']]
                                 if state["seed_on_create"] and len(projected) == 1 else [])
                if create_videos:
                    attempt['videos'] = create_videos
                if not finalize(self.repository.set_mirror_attempt, playlist_id, state['local_revision'], attempt,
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
                        finalize(self.repository.clear_rejected_mirror_create, playlist_id, marker)
                    raise
            if not remote_id or not finalize(self.repository.link_mirror, playlist_id, account, remote_id, attempt['marker']):
                return 'pending_create'
            state = self.repository.mirror_state(playlist_id)
            projected = self.projection(state)
        return self._read_mirror(playlist_id, client, state, projected, attempt,
                                 observe_only=observe_only, movable_video_ids=movable_video_ids)

    def observe_playlist_sources(self, state, projected, remote, tracks):
        """Retain verified substitutes from a complete read, including a lost write reply."""
        if not learn_playlist_sources(self.playlists, state, projected, remote, tracks):
            return state
        return self._current_mirror_target(state)

    def _read_mirror(self, playlist_id, client, state, projected, attempt, *, observe_only, movable_video_ids):
        remote_id = state["provider_playlist_id"]
        detail = with_retry(lambda: playlist_if_present(client, remote_id))
        if self._current_mirror_target(state) is None:
            return 'changed'
        if detail is None:
            if (state['scope_kind'] == 'app' and not state['mirror_baseline']
                    and 'prior_remote' not in (attempt or {})):
                # A newly created playlist can return 404 until YouTube indexes
                # it. Its saved ID and create attempt must survive that read;
                # only a previously confirmed mirror can be treated as removed.
                return 'pending_create'
            absent, detail = with_retry(lambda: absence_after_missing_detail(client, remote_id))
            if self._current_mirror_target(state) is None:
                return 'changed'
            if not absent and detail is None:
                return 'pending_remote'
        if detail is None:
            # Both independent reads missed a mirror absent from the library.
            # Preserve local order and permit an app-owned mirror to be recreated.
            if state['scope_kind'] == 'app':
                return ('remote_removed' if finalize(self.repository.retire_mirror, playlist_id, remote_id)
                        else 'changed')
            finalize(self.repository.set_mirror_attempt, playlist_id, state['local_revision'],
                     {'kind': 'conflict', 'reason': 'missing_remote', 'observed_at': time.time()})
            return 'missing_remote'
        remote = remote_items(detail)
        updated = self.observe_playlist_sources(state, projected, remote, detail['tracks'])
        if updated is None:
            return 'changed'
        if updated is not state:
            state = updated
            projected = self.projection(state)
        recordings = PlaylistRecordings(state)
        projected = recordings.provider_order(projected, remote)
        if movable_video_ids:
            movable = {recordings.identity(video) for video in movable_video_ids}
            movable_video_ids = {item['video_id'] for item in projected
                                 if recordings.identity(item['video_id']) in movable}
        if (attempt and attempt.get('kind') == 'create' and attempt.get('videos')
                and recordings.order(remote[:len(attempt['videos'])]) !=
                    [recordings.identity(video) for video in attempt['videos']]):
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
        return self._reconcile_user_playlist(playlist_id, client, state, projected, detail, remote, attempt,
            observe_only=observe_only, movable_video_ids=movable_video_ids)

    def _reconcile_user_playlist(self, playlist_id, client, state, projected, detail, remote, attempt, *,
                                 observe_only, movable_video_ids):
        baseline = state['mirror_baseline']
        recordings = PlaylistRecordings(state)
        observed = recordings.order(remote)
        before = recordings.order(baseline['items']) if baseline else []
        if attempt and attempt.get('kind') == 'conflict':
            # A stale read or a substituted Music video can leave an already
            # correct native queue marked conflicted. Recover by observation;
            # never replay that uncertain write or overwrite a different queue.
            if ([item['video_id'] for item in remote] == [item['video_id'] for item in projected]
                    and (detail.get('title') or state['title']) == state['title']):
                return ('confirmed' if finalize(self.repository.confirm_mirror, playlist_id,
                    self._confirmed_baseline(state, projected, remote, detail=detail)) else 'changed')
            # A concurrent edit was detected before dispatch. Once the saved
            # recordings are intact, resume the pending local change normally.
            if (attempt.get('reason') != 'concurrent_edits' or not baseline
                    or observed != before or detail.get('title') != baseline['title']):
                return 'conflict'
        if baseline is None:
            # A previously created import can already contain a prefix. Attach
            # those occurrences to the same local rows and append only the rest.
            prefix = projected[:len(remote)]
            if remote and ('prior_remote' not in (attempt or {}) or observed != recordings.order(prefix)):
                # An unobserved first state of a user playlist cannot justify
                # removing songs. Generated queues use their saved order above.
                finalize(self.repository.set_mirror_attempt, playlist_id, state['local_revision'],
                         {'kind': 'conflict', 'reason': 'unconfirmed_initial_remote', 'observed_at': time.time()})
                return 'conflict'
            if observe_only:
                return 'pending_create'
            baseline = self._confirmed_baseline(state, prefix, remote, title=detail.get('title') or state['title'])
            before = observed
            if not finalize(self.repository.confirm_mirror, playlist_id, baseline,
                    attempt_marker=attempt['marker'] if attempt and attempt['kind'] in ('create', 'radio_launch') else None):
                return 'changed'
            state = self.repository.mirror_state(playlist_id)
            attempt = None
        # Handles address moves and removals. A regenerated handle alone
        # changes neither playlist membership nor order.
        remote_changed = observed != before
        desired = recordings.order(projected)
        # Music appends the available songs before restoring their positions.
        # A partial batch must preserve the old sequence on both sides and
        # contain only requested additional occurrences.
        pending_order = iter(desired)
        partial_append = (attempt is not None and attempt.get("kind") in ("update", "published")
            and observed != before and attempt.get("local_revision") == state["local_revision"]
            and observed[:len(before)] == before and all(song in pending_order for song in before)
            and not (Counter(observed) - Counter(desired)))
        retry_order = False
        if attempt and attempt.get('kind') == 'update':
            if attempt['local_revision'] != state['local_revision']:
                # A newer local edit replaces the browser's remaining positive
                # requirements; already completed additions remain useful work.
                return self._repair_mirror(playlist_id, client, state, projected, detail,
                    observe_only=observe_only, movable_video_ids=movable_video_ids)
            if (observed == [recordings.identity(video) for video in attempt['videos']]
                    and detail.get('title') == attempt['title']):
                confirmed = self._confirmed_baseline(state, projected, remote, detail=detail)
                return ('confirmed' if finalize(self.repository.confirm_mirror,
                    playlist_id, confirmed, attempt_marker=attempt['marker']) else 'changed')
            if observed != before:
                if not partial_append:
                    outcome = self._recover_update(playlist_id, state, projected, remote, detail, attempt)
                    if outcome == "baseline_advanced":
                        state = self.repository.mirror_state(playlist_id)
                        baseline = state["mirror_baseline"]
                        remote_changed = True
                    elif outcome == "retry_order":
                        retry_order = True
                    else:
                        return outcome
            elif time.time() - attempt['started_at'] < MIRROR_READBACK_WAIT_S:
                # An unchanged read can lag an append whose reply was lost.
                # Preserve its existing readback window before another write.
                return 'pending_update'
        return self._apply_user_edits(playlist_id, client, state, projected, detail, remote, baseline,
            import_edits=remote_changed and not partial_append and not retry_order,
            observe_only=observe_only, movable_video_ids=movable_video_ids)

    def _recover_update(self, playlist_id, state, projected, remote, detail, attempt):
        """Distinguish a lagging reorder from new edits after a completed append."""
        recordings = PlaylistRecordings(state)
        intended = Counter(map(recordings.identity, attempt['videos']))
        pending_removals = Counter(map(recordings.identity, attempt.get('observed') or ())) - intended
        observed = Counter(recordings.order(remote))
        if not (intended - observed) and not (observed - intended - pending_removals):
            if any(not item['handle'] for item in remote):
                return 'pending_handles'
            return 'retry_order'

        if intended and not pending_removals and detail.get('title') == attempt['title']:
            # Consume each occurrence once, in order. Confirm our own changes
            # first so the ordinary import path can adopt intervening additions.
            cursor = iter(remote)
            matched = []
            for recording in map(recordings.identity, attempt['videos']):
                hit = next((item for item in cursor if recordings.identity(item['video_id']) == recording), None)
                if hit is None:
                    break
                matched.append(hit)
            else:
                if any(not item['handle'] for item in remote):
                    return 'pending_handles'
                baseline = self._confirmed_baseline(state, projected, matched, detail=detail)
                if not finalize(self.repository.confirm_mirror, playlist_id, baseline, attempt_marker=attempt['marker']):
                    return 'changed'
                return 'baseline_advanced'
        finalize(self.repository.set_mirror_attempt, playlist_id, state['local_revision'],
                 {'kind': 'conflict', 'reason': 'interrupted_update', 'observed_at': time.time()})
        return 'conflict'

    def _apply_user_edits(self, playlist_id, client, state, projected, detail, remote, baseline, *,
                          import_edits, observe_only, movable_video_ids):
        remote_id = state["provider_playlist_id"]
        desired = [item["video_id"] for item in projected]
        remote_videos = [item["video_id"] for item in remote]
        remote_title = detail.get('title') or state['title']
        if (remote_title != baseline['title'] and state['title'] != baseline['title']
                and remote_title != state['title']):
            finalize(self.repository.set_mirror_attempt, playlist_id, state['local_revision'],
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
            return ('confirmed' if finalize(self.repository.confirm_mirror, playlist_id,
                self._confirmed_baseline(state, projected, remote, detail=detail)) else 'changed')
        if import_edits:
            if any(not item['handle'] for item in remote):
                return 'pending_handles'
            # Only an unchanged projected subsequence is safe to import. A local
            # reorder or replacement overlapping remote edits remains unresolved.
            recordings = PlaylistRecordings(state)
            if recordings.occurrences(projected) != recordings.occurrences(baseline['items']):
                finalize(self.repository.set_mirror_attempt, playlist_id, state['local_revision'],
                         {'kind': 'conflict', 'reason': 'concurrent_edits', 'observed_at': time.time()})
                return 'conflict'
            by_handle = {item['handle']: item for item in baseline['items'] if item['handle']}
            remaining = list(baseline['items'])
            matched = []
            for item in remote:
                prior = by_handle.get(item['handle'])
                if prior is None:
                    prior = next((old for old in remaining
                                  if recordings.identity(old['video_id']) == recordings.identity(item['video_id'])), None)
                if prior is not None:
                    if recordings.identity(prior['video_id']) != recordings.identity(item['video_id']) or prior not in remaining:
                        return 'pending_handles'
                    remaining.remove(prior)
                    matched.append({**item, 'local_id': prior['local_id']})
                else:
                    matched.append({**item, 'local_id': None})
            for item, track in zip(matched, detail['tracks']):
                if item['local_id'] is not None:
                    continue
                self.playlists.observe_video(track, video=item['video_id'])
            before_local = self.playlists.snapshot(playlist_id) if self.playlists.watching() else None
            merged_title = remote_title if state['title'] == baseline['title'] else state['title']
            if not finalize(self.repository.import_remote_projection, playlist_id, state['local_revision'],
                    state['mirror_baseline'], matched, title=merged_title):
                return 'changed'
            self.playlists.changed(before_local, playlist_id)
            return 'imported'
        if remote_title != baseline['title'] and state['title'] == baseline['title']:
            if not finalize(self.repository.import_remote_projection, playlist_id, state['local_revision'],
                    state['mirror_baseline'], [{**item} for item in baseline['items']], title=remote_title):
                return 'changed'
            return 'imported'
        return self._repair_mirror(playlist_id, client, state, projected, detail,
            observe_only=observe_only, movable_video_ids=movable_video_ids)

    @staticmethod
    def _baseline_unchanged(state, projected, remote, remote_title):
        if state['mirror_attempt'] is not None or not state['mirror_baseline']:
            return False
        baseline = state['mirror_baseline']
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
        remote = remote_items(detail)
        desired = [item['video_id'] for item in projected]
        remote_videos = [item['video_id'] for item in remote]
        if desired and remote_videos == desired and detail.get('title') == state['title']:
            baseline = state['mirror_baseline']
            if (not observe_only and (baseline is None or state['mirror_attempt'] is not None
                                      or baseline.get('local_revision') != state['local_revision'])):
                exact = bool(state['device_generated'])
                client.ensure_playlist_items(remote_id, self._mirror_requirements(state, projected, exact=exact),
                                             exact=exact)
            if self._baseline_unchanged(state, projected, remote, detail.get('title')):
                return 'confirmed'
            return ('confirmed' if finalize(self.repository.confirm_mirror, playlist_id,
                self._confirmed_baseline(state, projected, remote, detail=detail)) else 'changed')
        attempt = state['mirror_attempt']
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
                if not finalize(self.repository.set_mirror_attempt, playlist_id, state['local_revision'], attempt):
                    return 'changed'
            client.delete_playlist(remote_id)
            post_delete = with_retry(lambda: playlist_if_present(client, remote_id))
            if post_delete is None:
                absent, post_delete = with_retry(lambda: absence_after_missing_detail(client, remote_id))
                if not absent and post_delete is None:
                    return 'pending_retirement'
            if post_delete is None:
                return ('retired' if finalize(self.repository.retire_mirror, playlist_id, remote_id)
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
        if not finalize(self.repository.set_mirror_attempt, playlist_id, state['local_revision'],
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
            attempt = current['mirror_attempt'] if current else None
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
        confirmed_remote = remote_items(confirmed_detail)
        if (confirmed_detail.get('title') != state['title']
                or [item['video_id'] for item in confirmed_remote] != desired):
            return 'pending_update'
        return ('confirmed' if finalize(self.repository.confirm_mirror, playlist_id,
            self._confirmed_baseline(state, projected, confirmed_remote, detail=confirmed_detail), attempt_marker=marker)
            else 'changed')

    def recover_provider_first_playlist(self, client, account_id, remote_id, title, now):
        """Adopt a stopped older write without creating a second remote playlist."""
        detail = with_retry(lambda: playlist_if_present(client, remote_id))
        if detail is None:
            absent, detail = with_retry(lambda: absence_after_missing_detail(client, remote_id))
            if absent:
                return None
            if detail is None:
                raise ValueError('Playlist still listed but unreadable')
        remote_title = detail.get('title') or title
        tracks = detail['tracks']
        remote_items = [{'video_id': track.get('playlistVideoId') or track['videoId'],
                         'handle': track.get('setVideoId')} for track in tracks]
        existing = self.playlists.get_playlist_for_account(account_id, remote_id)
        if existing is None:
            normalized = [{**track, 'video_id': item['video_id']}
                          for track, item in zip(tracks, remote_items)]
            entries = self.playlists.video_entries(normalized)
            playlist_id = self.playlists.publish_playlist_snapshot(
                account_id, remote_id, remote_title, [entry[0] for entry in entries], now,
                expected_revision=self.playlists.playlist_revision(account_id, remote_id),
                remote_items=remote_items)
            if playlist_id is None:
                raise ValueError('Playlist destination changed during recovery')
        else:
            playlist_id = existing.id
            finalize(self.repository.seed_import_baseline, playlist_id, remote_title, remote_items)
        return playlist_id

    def find_transfer_create(self, playlist_id, client, title, marker):
        state = self.repository.mirror_state(playlist_id)
        if state is not None and state['provider_playlist_id']:
            return state['provider_playlist_id']
        return self._adopt_marked_create(client, title, marker)
