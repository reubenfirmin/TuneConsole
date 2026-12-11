"""Configured local scripts. Event producers enqueue; only this worker executes."""
import copy
import json
import logging
import os
import queue
import signal
import subprocess
import threading
import time
from collections import deque
from uuid import uuid4

from yt_playlist.core.command_contract import CommandDefinition, CommandTrigger, PREFIX
from yt_playlist.core import command_input

log = logging.getLogger(__name__)
OUTPUT_BYTES = 16 * 1024


class CustomCommands:
    def __init__(self, settings, history, metadata, resolve, *, already_liked=None,
                 playlist=None, work, now=time.time, lock=None):
        self.settings, self.history, self.metadata, self.resolve = settings, history, metadata, resolve
        self.now = now
        self.already_liked = already_liked or (lambda _recording_id: False)
        self.playlist = playlist or (lambda _playlist_id: None)
        self.work = work
        # Own an independent lock for in-memory command state/dispatch; never
        # borrow the SQLite writer lock or hold self.lock across DB or subprocess I/O.
        self.lock = lock if lock is not None else threading.RLock()
        self._config_lock = threading.RLock()
        self.pending = queue.Queue()
        self.future = None
        self.process = None
        self.stopping = threading.Event()
        self.definitions = {}
        self.playbacks = {}
        self.local_events = deque(maxlen=2048)
        for key, raw in settings.get_settings_with_prefix(PREFIX).items():
            try:
                saved = json.loads(raw)
                # Upgrade the former single-event setting in place. Runtime and
                # subsequent writes use only the multiple-event definition.
                upgrade = isinstance(saved, dict) and 'trigger' in saved and 'triggers' not in saved
                if upgrade:
                    trigger = CommandTrigger.model_validate(saved.pop('trigger'))
                    saved['triggers'] = [] if trigger.kind == 'manual' else [trigger.model_dump()]
                definition = CommandDefinition.model_validate(saved)
                if upgrade:
                    settings.set_setting(key, definition.model_dump_json())
                self.definitions[key] = definition
            except ValueError:
                log.exception('Invalid command definition %s', key)

    def list(self):
        with self.lock:
            return [{'id': key, **value.model_dump()} for key, value in self.definitions.items()]

    def save(self, definition, key=None):
        definition = CommandDefinition.model_validate(definition)
        with self._config_lock:
            with self.lock:
                if key is not None and key not in self.definitions:
                    raise ValueError('Command no longer exists')
                key = key or PREFIX + uuid4().hex
                proposed = {**self.definitions, key: definition}
            upstreams = {command_id: next((trigger.command_id for trigger in value.triggers
                         if trigger.kind == 'command_exit'), None)
                         for command_id, value in proposed.items()}
            for start in proposed:
                seen, current = set(), start
                while upstreams.get(current) is not None:
                    if current in seen:
                        raise ValueError('Commands cannot trigger each other in a cycle')
                    seen.add(current)
                    current = upstreams[current]
                    if current not in proposed:
                        raise ValueError('Choose an existing upstream command')
            self.settings.set_setting(key, definition.model_dump_json())
            with self.lock:
                self.definitions = proposed
        return key

    def delete(self, key):
        with self._config_lock:
            with self.lock:
                if any(trigger.command_id == key for value in self.definitions.values() for trigger in value.triggers):
                    raise ValueError('Change commands that depend on this command first')
            self.settings.delete_setting(key)
            with self.lock:
                self.definitions.pop(key, None)

    def interested(self, *kinds):
        with self.lock:
            return any(value.enabled and any(value.matches(kind) for kind in kinds)
                       for value in self.definitions.values())

    def event(self, kind, *, recording_id=None, video_id=None, local_id=None, at=None, **context):
        return {'id': uuid4().hex, 'kind': kind, 'timestamp': self.now() if at is None else at,
                'recording_id': recording_id, 'video_id': video_id, 'local_id': local_id, **context}

    def preview(self, event):
        event = copy.deepcopy(event)
        recording = event.get('recording_id')
        if recording is None and (event.get('video_id') or event.get('local_id')):
            recording = self.resolve(event)
            if recording is None:
                raise ValueError('Track no longer exists')
            event['recording_id'] = recording
        snapshot = self.metadata(recording) if recording is not None else None
        return {'contract_version': command_input.VERSION, 'metadata': command_input.metadata(snapshot),
                'event': command_input.event(event)}

    def emit(self, kind, **context):
        with self.lock:
            definitions = [(key, value) for key, value in self.definitions.items()
                           if value.enabled and value.matches(kind) and kind != 'manual']
            liked_definitions = ([(key, value) for key, value in self.definitions.items()
                                  if value.enabled and value.matches('play_complete_already_liked')
                                  and not value.matches('play_complete')]
                                 if kind == 'play_complete' else [])
            if not definitions and not liked_definitions:
                return
            if definitions:
                event = self.event(kind, **context)
                for key, definition in definitions:
                    self._enqueue(key, definition, event)
        if liked_definitions:
            recording = self.resolve(context)
            if recording is not None and self.already_liked(recording):
                liked_event = self.event('play_complete_already_liked', **{**context, 'recording_id': recording})
                with self.lock:
                    for key, definition in liked_definitions:
                        self._enqueue(key, definition, liked_event)

    def manual(self, key, tracks, *, kind='manual', context=None):
        # Resolve the complete selection before enqueueing anything. A bad final
        # item cannot leave a partially submitted batch that the UI might retry.
        with self.lock:
            definition = self.definitions.get(key)
            if definition is None or not definition.enabled:
                raise ValueError('Choose an enabled command')
        events = []
        for track in tracks:
            event = self.event(kind, **track, **(context or {}))
            event['recording_id'] = self.resolve(event)
            if event['recording_id'] is None:
                raise ValueError('Track no longer exists')
            # Existence only; metadata is assembled off the request path.
            events.append(event)
        if not events:
            raise ValueError('Select at least one track')
        with self.lock:
            definition = self.definitions.get(key)
            if definition is None or not definition.enabled:
                raise ValueError('Choose an enabled command')
            for event in events:
                self._enqueue(key, definition, event)
        return len(events)

    def _enqueue(self, key, definition, event):
        if self.stopping.is_set():
            raise ValueError('Commands are stopping')
        self.pending.put((uuid4().hex, key, definition.model_copy(deep=True), copy.deepcopy(event)))
        if self.future is None or self.future.done():
            self.future = self.work.start_worker(self._work, name='custom-commands')

    def _work(self):
        while True:
            item = self.pending.get()
            try:
                if item is None:
                    return
                self.work.run_worker('custom_command', self._execute, *item)
            except Exception:
                log.exception('Command execution failed')
            finally:
                self.pending.task_done()
            with self.lock:
                if self.pending.empty():
                    # An idle queue must not keep the application's activity
                    # counter busy (or prevent normal idle shutdown).
                    self.future = None
                    return
            self.work.checkpoint()

    def _execute(self, run_id, key, definition, event):
        if (event['kind'] == 'play_complete_already_liked'
                and self.history.recent_like_run(definition.argv, event.get('recording_id'), self.now() - 86400)):
            return None
        started = self.now()
        record = {'id': run_id, 'command_id': key, 'command_name': definition.name,
                  'argv': definition.argv, 'event': event, 'started_at': started,
                  'exit_code': None, 'stdout': '', 'stderr': '', 'output_truncated': False}
        envelope = None
        try:
            if self.stopping.is_set():
                record['status'] = 'cancelled'
                return record
            envelope = self.preview(event)
            record['event'] = envelope['event']
            record['track_title'] = (envelope['metadata'] or {}).get('title')
            stdin = json.dumps(envelope, ensure_ascii=False, allow_nan=False).encode()
            if self.stopping.is_set():
                record['status'] = 'cancelled'
                return record
            process = subprocess.Popen(definition.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, shell=False, start_new_session=True)
            with self.lock:
                if self.stopping.is_set():
                    cancelled = True
                else:
                    cancelled = False
                    self.process = process
            if cancelled:
                self._terminate(process)
                record['status'] = 'cancelled'
                return record
            outputs = {}

            def drain(name, pipe):
                excerpt, total = bytearray(), 0
                try:
                    with pipe:
                        while chunk := pipe.read(8192):
                            total += len(chunk)
                            excerpt.extend(chunk[:max(0, OUTPUT_BYTES - len(excerpt))])
                finally:
                    outputs[name] = (bytes(excerpt).decode('utf-8', errors='replace'), total > OUTPUT_BYTES)

            readers = [threading.Thread(target=drain, args=(name, pipe), daemon=True)
                       for name, pipe in [('stdout', process.stdout), ('stderr', process.stderr)]]
            for reader in readers:
                reader.start()
            try:
                with process.stdin:
                    process.stdin.write(stdin)
            except (BrokenPipeError, OSError):
                pass
            while process.poll() is None:
                self.work.checkpoint()
                if self.stopping.wait(.1):
                    self._terminate(process)
            # Children must not keep inherited output pipes open after their
            # command exits. End the command's process group before joining.
            self._terminate(process, wait=False)
            for reader in readers:
                reader.join()
            record.update(exit_code=process.returncode,
                          status='cancelled' if self.stopping.is_set() else 'finished')
            for name, (excerpt, truncated) in outputs.items():
                record[name] = excerpt
                record['output_truncated'] |= truncated
        except Exception as error:
            log.exception('Cannot run command %s', definition.name)
            record.update(status='failed', stderr=str(error)[:OUTPUT_BYTES])
        finally:
            with self.lock:
                self.process = None
            record['finished_at'] = self.now()
            try:
                self.history.append(record)
            except OSError:
                log.exception('Cannot append command execution history')
        if record.get('status') == 'finished' and envelope is not None:
            with self.lock:
                for downstream, value in self.definitions.items():
                    if value.enabled and any(trigger.kind == 'command_exit'
                            and trigger.command_id == key and trigger.exit_code == record['exit_code']
                            for trigger in value.triggers):
                        chained = self.event('command_exit', recording_id=envelope['event'].get('recording_id'),
                            upstream={'command_id': key, 'run_id': run_id, 'exit_code': record['exit_code']},
                            original_event=envelope['event'])
                        self._enqueue(downstream, value, chained)
        return record

    @staticmethod
    def _terminate(process, *, wait=True):
        try:
            os.killpg(process.pid, signal.SIGTERM if wait else signal.SIGKILL)
        except ProcessLookupError:
            pass
        if wait:
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()

    def shutdown(self):
        with self.lock:
            if self.stopping.is_set():
                return
            self.stopping.set()
            process = self.process
            if self.future is not None and not self.future.done():
                self.pending.put(None)
        if process is not None:
            self._terminate(process)
