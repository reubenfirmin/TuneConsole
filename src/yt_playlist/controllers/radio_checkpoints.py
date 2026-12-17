"""Order Radio catalog admission, checkpoint files and SQL publication."""
from copy import deepcopy
import json
import time

from yt_playlist.core import radio_checkpoint, radio_checkpoint_policy as policy, radio_journal
from yt_playlist.core.worker_coordinator import finalizer

ORIGIN_KEYS = ('radio_session_playlist_ids', 'radio_playlist_ytm', 'radio_playlist_a_ytm', 'radio_playlist_b_ytm')


class RadioCheckpoints:
    def __init__(self, repository, tracks, files, guard, *, evidence=lambda: None):
        self.repository, self.tracks = repository, tracks
        self.files, self.guard = files, guard
        self.evidence = evidence

    def protected_app_mirrors(self):
        return self.repository.protected_app_mirrors()

    def launch_receipts(self):
        return self.repository.launch_receipts()

    def first_sounds(self):
        return self.repository.first_sounds()

    @finalizer
    def save_first_sounds(self, state, *, new=False):
        self.repository.save_first_sounds(state, new=new)

    @finalizer
    def reserve_launch(self, launch_id, episode):
        return self.repository.reserve_launch(launch_id, episode)

    def load(self):
        with self.files.retained():
            facts = self.repository.checkpoint_facts()
            header = facts['header']
            if header is None:
                return None, None
            state = self.files.read(self._reference(header), kind='radio-session', owner=header['id'])
            policy.project_queue(state, header, facts['queue'])
            if state.get('local_id') is None and header.get('local_playlist_id') is not None:
                state['local_id'] = header['local_playlist_id']
            revision = (header['id'], header['revision'])
            return state, revision

    def journal(self, episode, *, until=None, replaced=None):
        """Read the episode independently of whichever session currently owns playback."""
        with self.files.retained():
            header = self.repository.journal_header(episode)
            if not header:
                return None
            state = self.files.read(self._reference(header), kind='radio-session', owner=episode)
            start = state.get('started_at')
            stopped = header['status'] in ('stopping', 'stopped')
            end = state.get('ended_at', header['updated_at'] if stopped or not header['selected'] else until)
            events = replaced[1] if replaced and replaced[0] == episode else state.get('journal')
            if events is None:
                events = radio_journal.historical(state)
            partial = state.get('partial') or 'journal' not in state or any(e['at'] is None for e in events)
            if partial and until is None and (evidence := self.evidence()):
                radio_journal.recover_choices(events, episode, evidence)
            plays, feedback = self.repository.journal_observations(
                episode, start, end if end is not None else time.time()) if start is not None else ([], [])
            # Listening writes can finish after the queue was replaced.
            return dict(episode_id=episode, started_at=start, ended_at=end, archived=state.get('archived', False),
                        partial=partial, journal=radio_journal.timeline(events, plays, feedback))

    def _document(self, owner, state):
        integrity = self.files.describe('radio-session', owner, state)
        file_id = self.repository.reserve_file(owner, integrity)
        reference = self.files.publish_reserved(file_id, 'radio-session', owner, state, expected=integrity)
        return file_id, reference

    @finalizer
    def save(self, encoded, *, expected, replaced=None):
        with self.guard(), self.files.retained():
            state = json.loads(encoded)
            owner, account = state.get('episode_id'), state.get('identity')
            facts = self.repository.save_facts(owner if isinstance(owner, str) else None)
            head = facts['head']
            observed = (head['id'], head['revision']) if head else None
            if observed != expected:
                raise ValueError('Radio session changed in another worker; reload its checkpoint')
            if not isinstance(owner, str) or not owner:
                raise ValueError('Radio checkpoint requires an episode ID')
            if state.get('app_owned') is not True or account is not None or type(state.get('local_id')) is not int:
                raise ValueError('Radio checkpoint requires its app playlist')
            existing = facts['existing']
            if existing and (existing['account_id'] != account or not head or head['id'] != owner):
                raise ValueError('Radio episode identity cannot be reassigned or resurrected')
            revision = existing['revision'] + 1 if existing else 1
            phase = radio_checkpoint.normalize(state)['phase']
            now = time.time()
            started = set()
            if existing and state.get('position', -1) > 0 and state.get('started_at') is not None:
                occurrences, plays = self.repository.queue_observations(
                    owner, state['local_id'], state['started_at'], now)
                # Queue selection can precede output. Use the same scoped
                # playback evidence as the journal, including short local plays.
                visits = radio_journal.timeline(state.get('journal', []), plays, ())
                heard = {event.get('occurrence') for event in visits if event['kind'] == 'play'}
                started = {i for i, occurrence in enumerate(occurrences) if occurrence in heard}
            queue = policy.queue(state, started)
            # Metadata reconciliation can change a title/artist key while
            # this session is playing. Its saved recording IDs stay valid.
            rows = [(position, track['recording_id'], None, None, status)
                    for position, (track, status) in enumerate(queue)]
            archive = None
            if head and head['id'] != owner:
                previous = self.journal(head['id'], until=now, replaced=replaced)
                archive = self._document(head['id'], dict(previous, archived=True))
            file_id, reference = self._document(owner, state)
            return self.repository.publish(state, phase, revision, reference, rows,
                                           file_id=file_id, expected=expected, now=now, archive=archive)

    def occurrence_track(self, episode, occurrence):
        return self.repository.occurrence_track(episode, occurrence)

    @finalizer
    def finish(self, episode, ending, *, at, track=None):
        with self.guard(), self.files.retained():
            header = self.repository.journal_header(episode)
            if not header or header['selected']:
                return False
            state = self.files.read(self._reference(header), kind='radio-session', owner=episode)
            events = (deepcopy(state['journal']) if isinstance(state.get('journal'), list)
                      else radio_journal.historical(state))
            resolved_track = track
            if resolved_track is None and (occ := ending.get('occurrence')) is not None:
                resolved_track = self.repository.occurrence_track(episode, occ)
            if not radio_journal.finish(events, at=at, **ending, track=resolved_track):
                return False
            existing_end = state.get('ended_at', header['updated_at'])
            end = at if existing_end is None else max(existing_end, at)
            if state.get('archived'):
                start = state.get('started_at')
                plays, feedback = (self.repository.journal_observations(episode, start, end)
                                   if start is not None else ([], []))
                updated = dict(state, ended_at=end, journal=radio_journal.timeline(events, plays, feedback))
            else:
                updated = dict(state, ended_at=end, journal=events)
            file_id, reference = self._document(episode, updated)
            return self.repository.update_archived(episode, header['revision'], reference, end, file_id=file_id)

    @finalizer
    def remember_playlists(self, playlists, account=None):
        playlists = list(playlists)
        if any(not isinstance(value, str) or not value for value in playlists):
            raise ValueError('Radio origin requires a provider playlist ID')
        with self.guard():
            self.repository.remember_playlists(playlists, account)

    def playlist_ids(self):
        return self.repository.playlist_ids()

    @staticmethod
    def _reference(header):
        return tuple(header[key] for key in ('recovery_filename', 'recovery_digest', 'recovery_bytes'))
