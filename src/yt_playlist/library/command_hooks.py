"""Connect committed domain actions to optional command subscriptions."""
import logging
from collections import Counter

log = logging.getLogger(__name__)


class CommandHooks:
    """A session's domain events reach only its connected command worker."""

    def __init__(self):
        self._commands = None

    def connect_commands(self, commands):
        self._commands = commands

    def disconnect_commands(self, commands):
        if self._commands is commands:
            self._commands = None

    def playback_started(self, *, video_id, at, account_id, body):
        commands = self._commands
        if (commands is None or not video_id or body.get('bindingConflict')
                or body.get('videoVerified') is False or body.get('outputReady') is False):
            return
        with commands.lock:
            previous = commands.playbacks.get(account_id)
            if previous and previous['video_id'] == video_id and not previous['exit'] and not previous['stopped']:
                return
            commands.playbacks[account_id] = {'video_id': video_id, 'exit': False, 'stopped': False}
        self.emit('now_playing', video_id=video_id, at=at, account_id=account_id,
             playback_source={'source': 'youtube', 'video_id': video_id}, playback=body)

    def playback_state(self, *, video_id, at, account_id, body):
        # Native media events also cover playback already present when the app
        # connected. They must not depend on whether a history row was newly added.
        if (body.get('paused') is False and body.get('brandKnown') is True
                and not body.get('muted') and not body.get('tabMuted') and body.get('volume') != 0):
            self.playback_started(video_id=video_id, at=at, account_id=account_id, body=body)

    def playback_exit(self, *, video_id, at, account_id, body, kind, position, duration):
        from yt_playlist.library.listen_derive import classify_exit
        commands = self._commands
        if commands is None or not video_id:
            return
        with commands.lock:
            state = commands.playbacks.setdefault(account_id, {'video_id': video_id, 'exit': False, 'stopped': False})
            if state['video_id'] != video_id:
                return
            context = dict(video_id=video_id, at=at, account_id=account_id,
                playback_source={'source': 'youtube', 'video_id': video_id}, playback=body)
            outcome = classify_exit(position, duration)
            # A continuation closes the outgoing YouTube document during queue
            # handoff. It is still this song's real exit; the position decides
            # completion or skip, and the per-playback state prevents duplicates.
            if not state['exit'] and outcome != 'unknown':
                state['exit'] = True
                self.emit('play_complete' if outcome == 'completion' else 'skip', **context)
            if kind in {'ended', 'bye'} and not state['stopped']:
                state['stopped'] = True
                self.emit('playback_ended', **context)

    def interested(self, *kinds):
        commands = self._commands
        return commands is not None and commands.interested(*kinds)

    def emit(self, kind, **context):
        commands = self._commands
        if commands is not None:
            try:
                commands.emit(kind, **context)
            except Exception:
                # A script configuration must not roll back the action it observes.
                log.exception('Cannot enqueue %s command', kind)

    def playlist_snapshot(self, identity):
        commands = self._commands
        if commands is None or not commands.interested('playlist_changed', 'manual_playlist_add', 'mixtape_add'):
            return None
        return commands.repository.playlist(identity) if identity is not None else None

    def playlist_changed(self, before, identity):
        after = self.playlist_snapshot(identity)
        if after is None:
            if before is None:
                return
            after = {**before, 'entries': [], 'deleted': True}
        old = (before or {}).get('entries', [])
        new = after['entries']
        # Occurrence row IDs can change when a remote playlist is republished.
        # Compare its musical/source content and order, not storage row allocation.
        def key(entry):
            return (entry['recording_id'], entry['source_id'])
        if (before and not after.get('deleted') and before['title'] == after['title']
                and [key(e) for e in old] == [key(e) for e in new]):
            return
        remaining = Counter(key(entry) for entry in old)
        added = []
        for entry in new:
            if remaining[key(entry)]:
                remaining[key(entry)] -= 1
            else:
                added.append(entry)
        retained = Counter(key(entry) for entry in new)
        removed = []
        for entry in old:
            if retained[key(entry)]:
                retained[key(entry)] -= 1
            else:
                removed.append(entry)
        common = Counter(key(entry) for entry in old) & Counter(key(entry) for entry in new)
        def retained_order(entries):
            available = common.copy()
            result = []
            for entry in entries:
                identity = key(entry)
                if available[identity]:
                    result.append(identity)
                    available[identity] -= 1
            return result
        self.emit('playlist_changed', playlist=after, changes={'added': added, 'removed': removed,
             'before': old, 'reordered': retained_order(old) != retained_order(new)})
        kind = 'mixtape_add' if after['device_generated'] or after['origin'] == 'tuneconsole' else 'manual_playlist_add'
        for entry in added:
            self.emit(kind, recording_id=entry['recording_id'], playlist=after, entry=entry)

    def group_snapshot(self):
        commands = self._commands
        if commands is not None and commands.interested('grouped', 'regrouped'):
            return commands.repository.memberships()

    def groups_changed(self, before):
        if before is None:
            return
        after = self.group_snapshot()
        if after is None:
            return
        for recording in before.keys() | after.keys():
            old, new = before.get(recording, set()), after.get(recording, set())
            if old != new:
                self.emit('regrouped' if old else 'grouped', recording_id=recording,
                     previous_groups=sorted(old), groups=sorted(new))
