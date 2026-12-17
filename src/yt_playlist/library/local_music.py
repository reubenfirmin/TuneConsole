"""Scan and identify audio in registered music folders."""

import json
import logging
import os
from pathlib import Path
import shlex
import stat
from threading import Event
import time
from uuid import uuid4

from yt_playlist.core.activity import WorkClosing
from yt_playlist.core.domain_lock import DomainLock
from yt_playlist.core.worker_coordinator import checkpoint as worker_checkpoint, finalizer
from yt_playlist.core.local_source_policy import (
    SCAN_CHECKPOINT, confirmed_source, source_available, verified_identification,
)
from yt_playlist.library.local_audio_files import (
    AUDIO_FORMATS, LOOKUP_RETRY_SECONDS, file_revision, open_registered_audio)
from yt_playlist.library import (
    local_catalog, local_filename_formats, local_music_identification, local_music_review, local_scan,
)
from yt_playlist.providers import acoustid


SCAN_CHECKPOINT_INTERVAL = 128
SCAN_CHECKPOINT_SECONDS = 15
ACOUSTID_REMINDER_DELAY = 86400
ACOUSTID_REMINDER_DISMISSED = 'acoustid_nudge_dismissed_at'
FOLDER_CHECK_SECONDS = 60
logger = logging.getLogger(__name__)
FOLDER_UNAVAILABLE = "This music folder is unavailable. Restore TuneConsole's folder access or reconnect its drive, then rescan."


_registered_files = local_music_review.registered_files


def _collect_dir_mtimes(root_path):
    mtimes = {}
    for directory, subdirs, _ in os.walk(root_path, followlinks=False):
        subdirs.sort()
        mtimes[directory] = Path(directory).lstat().st_mtime_ns
    return mtimes


def _folder_available(root, folder):
    try:
        info = root.lstat()
        return (stat.S_ISDIR(info.st_mode) and os.access(root, os.R_OK | os.X_OK)
                and ('identity' not in folder or folder['identity'] == file_revision(info)[:2]))
    except OSError:
        return False


class LocalMusic:
    def __init__(self, store, work, stopping, now=time.time, *, youtube=lambda: None):
        self.store, self.work, self.stopping, self.now = store, work, stopping, now
        self.youtube = youtube
        self.lock = DomainLock('local music state', reentrant=True)
        stored = store.tracks.load_local_music(self.now())
        snapshot = stored
        if retries := snapshot.get('identity_retry'):
            # Retire the exhausted-budget checkpoint. An outage delays a lookup;
            # it must never permanently disable identification, including on restart.
            snapshot = {**snapshot, 'identity_retry': {
                provider: {'at': retry['at'] if retry['at'] is not None else self.now()}
                for provider, retry in retries.items()}}
        self.library_revision = uuid4().hex
        for root, folder in snapshot.get('folders', {}).items():
            if not _folder_available(Path(root), folder) and folder.get('available', True):
                snapshot = self._with_offline_folder(snapshot, root)
        self._catalog_reviews = {}
        self._published = stored, local_catalog.build(stored, shared=store.tracks.local_display_metadata())
        if stored.get('files'):
            store.tracks.restore_local_albums(stored, self.now())
        if snapshot != stored:
            self._publish(snapshot)
        self.progress = None
        self.identification_progress = None
        self._identification_active = False
        self._identification_batch = None
        self._pending_for_retry = None
        self.last_failure = None
        self.last_scan_folder = None
        self._identity_epoch = 0
        self._scan_cancel = Event()
        self._auto_scan_queue = []
        self._metadata_associations_started = False
        self._folder_dir_mtimes = {}
        self._folder_full_check_at = {}

    def _run_mutation(self, target, *args, **kwargs):
        if getattr(self.store, '_read_only', False) and hasattr(self.work, 'command'):
            coordinator = getattr(self.work, 'coordinator', None)
            if coordinator is None or not coordinator.current:
                return self.work.command(target, *args, **kwargs)
        return target(*args, **kwargs)

    def registered_source(self, identity):
        row = self.store.tracks.local_media_source(identity, self.now())
        if row is None:
            return None
        folder = self.snapshot.get('folders', {}).get(row['root'])
        if folder is None or row.get('probe_pending'):
            return None
        available = row.pop('_available')
        if not available and not folder.get('available', True) and _folder_available(Path(row['root']), folder):
            with self.lock:
                snapshot = self._published[0]
                next_snapshot = {**snapshot, 'folders': {**snapshot['folders'], row['root']: {
                    **snapshot['folders'][row['root']], 'available': True}}}
            self._run_mutation(self._publish, next_snapshot)
            available = True
        return row if available else None

    def published_state(self):
        """Return a consistent `(snapshot, catalog)` pair after refreshing once if needed."""
        self.catalog
        with self.lock:
            return self._published

    @property
    def snapshot(self):
        # Catalog imports can associate a file while Local music is already open.
        # Refresh the file facts with the same cached revision check as its art.
        return self.published_state()[0]

    @property
    def catalog(self):
        with self.lock:
            snapshot, catalog = self._published
        shared = self.store.tracks.local_display_metadata()
        if catalog.get('shared') == shared:
            return catalog
        stored = self.store.tracks.load_local_music(self.now())
        updated = local_catalog.build(stored, previous=snapshot, catalog=catalog, shared=shared)
        with self.lock:
            _, current_catalog = self._published
            if current_catalog is not catalog:
                # A newer publication already won. Never label it with the
                # shared metadata from an earlier read.
                return current_catalog
            self._published = stored, updated
            if updated['tracks'] != catalog['tracks']:
                self.library_revision = uuid4().hex
            return updated

    def play_counts(self):
        return self.store.tracks.local_sources.local_play_counts()

    def available_source(self, media_id, recording, *, allow_other_copy=False):
        self.catalog
        with self.lock:
            snapshot, catalog = self._published
        tracks = catalog['tracks']
        candidates = (media_id,)
        if allow_other_copy:
            candidates += tuple(identity for identity in catalog['copies'].get(recording, ()) if identity != media_id)
        for identity in candidates:
            track = tracks.get(identity)
            if not track or not track['available'] or recording not in (track['recordingReference'], track['originalReference']):
                continue
            row = snapshot['files'][identity]
            if self._file_current(Path(row['root']), row):
                return track['entry']
            self.observe_unavailable_folder(row['root'])
        return None

    def rate(self, media_id, reference, status, now, *, emit=True):
        if status not in {'LIKE', 'DISLIKE', 'INDIFFERENT'}:
            return False
        track = self.catalog['tracks'].get(media_id)
        if not track or track['recordingReference'] != reference:
            return False
        return self.store.choice_capture.record('local_rating', {'media_id': media_id,
            'reference': reference, 'recording_id': track['recordingId'],
            'status': status, 'emit': emit}, now)

    def record_listen(self, media_id, capture, reference, audible, generated, completed, timezone, *, playlist_id=None):
        from yt_playlist.core.listening_calendar import zone
        from yt_playlist.library.listen_derive import COMPLETION_RATIO
        from yt_playlist.repos.listening_writes import machine_timezone

        track = self.catalog['tracks'].get(media_id)
        if not track:
            return 'retry'
        if reference not in (track['recordingReference'], track['originalReference']):
            return 'rejected'
        duration = track['duration']
        minimum = duration * COMPLETION_RATIO if completed else min(30, duration / 2)
        if not duration or not minimum <= audible <= duration + 1 or (completed and not generated):
            return 'rejected'
        self.store.choice_capture.record('local_listen', {'media_id': media_id, 'capture': capture,
            'reference': reference, 'recording_id': track['recordingId'],
            'audible': audible, 'generated': generated, 'completed': completed,
            'timezone': timezone if zone(timezone) is not None else machine_timezone(),
            'playlist_id': playlist_id}, self.now())
        return 'accepted'

    def observe_unavailable_folder(self, root):
        with self.lock:
            if self.progress is not None:
                return
        try:
            self._run_mutation(self._mark_offline, root, require_idle=True)
        except Exception:
            logger.exception('Could not record unavailable music folder: %s', root)

    def setup_status(self, *, snapshot=None):
        snapshot = self.snapshot if snapshot is None else snapshot
        folders = snapshot.get('folders', {})
        progress = self.progress
        return {'local_folders': folders,
                'local_filename_formats': local_filename_formats.load(self.store.settings),
                'local_container': os.environ.get('YT_PLAYLIST_CONTAINER') == '1',
                'local_flatpak': bool(os.environ.get('FLATPAK_ID')),
                'local_folder_grants': {root: shlex.join(['flatpak', 'override', '--user',
                    '--filesystem=' + root + ':ro', 'com.tuneconsole.TuneConsole']) for root in folders},
                'local_scan_result': folders.get(self.last_scan_folder),
                'local_scan': progress if progress and progress['phase'] == 'scan' else None,
                'local_scan_canceling': self._scan_cancel.is_set(),
                'local_scan_cancelled': self.last_failure == 'scan_cancelled',
                'local_scan_failed': self.last_failure == 'scan',
                'local_acoustid_needed': any(folder['indexed'] for folder in folders.values())
                and not acoustid.configured(self.store.settings)}

    def save_filename_formats(self, rows):
        rows = local_filename_formats.validate(rows)
        self.store.settings.set_setting(local_filename_formats.SETTING, json.dumps(rows))
        self.schedule_identification()

    def local_tracks(self, *, catalog=None, snapshot=None):
        if catalog is None or snapshot is None:
            current_snapshot, current_catalog = self.published_state()
            snapshot = current_snapshot if snapshot is None else snapshot
            catalog = current_catalog if catalog is None else catalog
        return local_music_review.local_track_rows(
            catalog, snapshot, acoustid.configured(self.store.settings),
            verified=verified_identification, confirmed=confirmed_source, is_available=source_available)

    @staticmethod
    def _identity_reason(row, snapshot, configured):
        return local_music_review.identity_reason(
            row, snapshot, configured, verified=verified_identification, confirmed=confirmed_source)

    def identity_review(self, identity):
        return local_music_review.build_identity_review(
            self, identity, configured=acoustid.configured(self.store.settings),
            verified=verified_identification, confirmed=confirmed_source)

    def review_identity(self, identity, token, action, reference):
        return local_music_review.apply_identity_review(self, identity, token, action, reference)

    def metadata(self, identity):
        return local_music_review.build_file_metadata(self.snapshot, identity)

    def edit_metadata(self, identity, metadata):
        return local_music_review.apply_file_metadata(self, identity, metadata)

    def has_folders(self):
        # Folder registration is published with every folder mutation. Navigation
        # needs no track metadata refresh or filesystem inspection.
        return bool(self._published[0].get('folders'))

    def _dirs_unchanged(self, root):
        cached = getattr(self, '_folder_dir_mtimes', {}).get(root)
        if not cached:
            return False
        try:
            for directory, mtime_ns in cached.items():
                if os.lstat(directory).st_mtime_ns != mtime_ns:
                    return False
        except OSError:
            return False
        return True

    def check_folders(self):
        """Find changed audio in every registered folder without probing unchanged files."""
        snapshot = self.snapshot
        for root, folder in snapshot.get('folders', {}).items():
            worker_checkpoint()
            if self.stopping():
                return
            if not _folder_available(Path(root), folder):
                self._mark_offline(root)
                continue
            known = {row['file']: tuple(row['revision']) for row in snapshot.get('files', {}).values()
                     if row['root'] == root}
            seen = set()
            try:
                if folder.get('available', True):
                    now_mono = time.monotonic()
                    last_full = getattr(self, '_folder_full_check_at', {}).get(root, 0.0)
                    if (root in getattr(self, '_folder_dir_mtimes', {})
                            and self.last_failure != 'scan'
                            and now_mono - last_full < 600
                            and self._dirs_unchanged(root)):
                        continue
                    for path, info in local_scan.audio_files(Path(root)):
                        worker_checkpoint()
                        if self.stopping():
                            return
                        if path.suffix.lower() not in AUDIO_FORMATS:
                            continue
                        name = str(path.relative_to(root))
                        seen.add(name)
                        if known.get(name) != tuple(file_revision(info)):
                            break
                    else:
                        if seen == known.keys():
                            if self.last_failure != 'scan':
                                self._folder_dir_mtimes[root] = _collect_dir_mtimes(Path(root))
                                self._folder_full_check_at[root] = time.monotonic()
                            continue
            except OSError:
                self._mark_offline(root)
                continue
            self._folder_dir_mtimes.pop(root, None)
            self._folder_full_check_at.pop(root, None)
            self._queue_auto_scan(root)

    @finalizer
    def _queue_auto_scan(self, root):
        with self.lock:
            self._folder_dir_mtimes.pop(root, None)
            self._folder_full_check_at.pop(root, None)
            if root in self._published[0].get('folders', {}) and root not in self._auto_scan_queue:
                self._auto_scan_queue.append(root)
        self._start_next_auto_scan()

    def _start_next_auto_scan(self):
        while True:
            with self.lock:
                if self.progress or self.stopping() or not self.work.accepting or not self._auto_scan_queue:
                    return
                root = self._auto_scan_queue.pop(0)
                if root not in self._published[0].get('folders', {}):
                    continue
            try:
                error = self.start_scan(root)
            except WorkClosing:
                return
            except Exception:
                logger.exception('Could not start automatic local music scan for %s', root)
                continue
            if error is None:
                return
            logger.info('Automatic local music scan skipped for %s: %s', root, error)

    def acoustid_reminder_due(self, settings, now):
        with self.lock:
            configured_at = self._published[0].get('configured_at')
        if configured_at is None or now - configured_at < ACOUSTID_REMINDER_DELAY or acoustid.configured(settings):
            return False
        return not settings.get_setting(ACOUSTID_REMINDER_DISMISSED)

    def _publish(self, snapshot, *, finish_scan=False, previous_files=None):
        with self.lock:
            previous = self._published[0] if hasattr(self, '_published') else None
            previous_catalog = self._published[1] if previous is not None else None
        snapshot = self.store.tracks.publish_local_music(
            snapshot, self.now(), finish_scan=finish_scan, previous=previous_files or previous) or snapshot
        if previous_files is not None and previous_files is not previous:
            # A different publication finished before this one started. The
            # writer applied only our changes, so the input can still contain
            # stale details for files we did not touch.
            snapshot = self.store.tracks.load_local_music(self.now())
        shared = self.store.tracks.local_display_metadata()
        catalog = local_catalog.build(snapshot, previous=previous, catalog=previous_catalog, shared=shared)
        with self.lock:
            if previous is None or self._published[0] is previous:
                self._published = snapshot, catalog
                valid = snapshot.get('files', {}).keys()
                if self._catalog_reviews:
                    self._catalog_reviews = {k: v for k, v in self._catalog_reviews.items() if k in valid}
                if finish_scan:
                    self._folder_dir_mtimes.clear()
                    self._folder_full_check_at.clear()
                self.library_revision = uuid4().hex
                return
            current, display = self._published
            self._published = current, {**display, 'shared': {}}
        # A concurrent refresh may have read the state before our commit.
        # Identification schedules its work directly from this cache.
        self.catalog

    @staticmethod
    def _with_offline_folder(snapshot, root):
        folders = snapshot['folders']
        return {**snapshot, 'folders': {**folders, root: {**folders[root], 'available': False}}}

    def _mark_offline_unlocked(self, root, *, require_idle=False):
        with self.lock:
            self._folder_dir_mtimes.pop(root, None)
            self._folder_full_check_at.pop(root, None)
            if require_idle and self.progress is not None:
                return
            snapshot = self._published[0]
            folder = snapshot.get('folders', {}).get(root)
        if folder and folder.get('available', True) and not _folder_available(Path(root), folder):
            self._publish(self._with_offline_folder(snapshot, root))

    @finalizer
    def _mark_offline(self, root, *, require_idle=False):
        self._mark_offline_unlocked(root, require_idle=require_idle)

    @staticmethod
    def _is_unidentified(row):
        return not (verified_identification(row) or confirmed_source(row))

    def _start(self, phase, target, args, progress):
        self.last_failure = None
        self.progress = {'phase': phase, **progress}
        self._identification_batch = None
        self.identification_progress = None
        try:
            self.work.start_worker(target, args=args, name=f'local music {phase}',
                                   worker='local_scan' if phase == 'scan' else 'local_identification',
                                   outcome=lambda: {'status': 'cancelled' if self.last_failure == 'scan_cancelled'
                                                    else 'failed' if self.last_failure else 'completed'})
        except Exception:
            self.progress = None
            raise

    def schedule_identification(self, *, reset=False):
        if reset:
            with self.lock:
                self._identity_epoch += 1
                self._identification_batch = None
                if not self._identification_active:
                    self.identification_progress = None
            self._save_identity_retry({})
        has_files = bool(self.snapshot.get('files'))
        with self.lock:
            if (not self._metadata_associations_started and has_files
                    and self.work.accepting and not self.stopping()):
                # Existing copies need the same association as new imports.
                # Reconcile history in the background, never during Home startup.
                self._metadata_associations_started = True
                try:
                    self.work.start_worker(self._associate_metadata, name='local recording association',
                                           worker='local_identification')
                except WorkClosing:
                    self._metadata_associations_started = False
                    return
        self._schedule_retry()

    def _associate_metadata(self):
        try:
            self.store.tracks.associate_local_metadata(self.now())
        except Exception:
            logger.exception('Could not reconcile local recording sources')

    def stop_identification_retry(self):
        with self.lock:
            self._cancel_retry()

    def _cancel_retry(self):
        self.work.coordinator.cancel('local recording retry')

    def _schedule_retry(self):
        with self.lock:
            pending = self._pending_for_retry
            self._pending_for_retry = None
            self._cancel_retry()
            if (self.progress or self._identification_active or self.stopping() or not self.work.accepting):
                return
        if pending is None:
            pending = list(self._pending_identification())
        deadlines = [deadline for _, _, deadline in pending if deadline is not None]
        with self.lock:
            if (self.progress or self._identification_active or self.stopping() or not self.work.accepting):
                return
            self._cancel_retry()
            if not deadlines:
                self._identification_batch = None
                self.identification_progress = None
                return
            self.work.schedule('local recording retry', self._resume_identification,
                               delay=max(.01, min(deadlines) - self.now()))

    def _resume_identification(self):
        local_music_identification.resume_identification(self)

    def _pending_identification(self):
        return local_music_identification.pending_identification(
            self, is_available=source_available, get_verified=verified_identification,
            get_confirmed=confirmed_source, is_acoustid_configured=acoustid.configured)

    def _save_identity_retry(self, retry):
        snapshot = self.snapshot.copy()
        if not retry:
            snapshot.pop('identity_retry', None)
        else:
            snapshot['identity_retry'] = retry
        if snapshot != self.snapshot:
            self._publish(snapshot)
            return True
        return False

    def start_scan(self, folder_text):
        folder_text = folder_text.strip()
        if not folder_text:
            return 'Enter a music folder.'
        try:
            folder = Path(folder_text).expanduser()
            if not folder.is_absolute():
                return 'Enter the full path to an available music folder.'
            if not folder.is_dir():
                with self.lock:
                    registered_missing = str(folder) in self._published[0].get('folders', {})
                    can_mark = registered_missing and self.progress is None
                if registered_missing:
                    if can_mark:
                        self._mark_offline(str(folder), require_idle=True)
                    return FOLDER_UNAVAILABLE
                return 'Enter the full path to an available music folder.'
            root = folder.resolve(strict=True)
            if root == Path(root.anchor):
                return 'Choose a music folder inside the drive.'
            identity = file_revision(root.stat())[:2]
            if not os.access(root, os.R_OK | os.X_OK):
                with self.lock:
                    can_mark = str(root) in self._published[0].get('folders', {}) and self.progress is None
                if can_mark:
                    self._mark_offline(str(root), require_idle=True)
                return FOLDER_UNAVAILABLE
        except PermissionError:
            with self.lock:
                can_mark = str(folder) in self._published[0].get('folders', {}) and self.progress is None
            if can_mark:
                self._mark_offline(str(folder), require_idle=True)
            return FOLDER_UNAVAILABLE
        except (OSError, RuntimeError, ValueError):
            return 'Choose an available music folder.'
        offline_root = None
        with self.lock:
            if self.progress is not None:
                if (self.progress.get('phase') == 'scan'
                        and self.progress.get('folder') == str(root)
                        and not self._scan_cancel.is_set()):
                    return None
                return 'Wait for the current Local music task to finish.'
            folders = self._published[0].get('folders', {})
            if folder_text in folders and folder_text != str(root):
                offline_root = folder_text
            else:
                for name, registered in folders.items():
                    if name == str(root):
                        if registered.get('identity', identity) != identity:
                            offline_root = name
                            break
                        continue
                    existing = Path(name)
                    if (root.is_relative_to(existing) or existing.is_relative_to(root)
                            or identity == registered.get('identity')):
                        return 'This folder overlaps a registered music folder.'
            if offline_root is None:
                self._folder_dir_mtimes.pop(str(root), None)
                self._folder_full_check_at.pop(str(root), None)
                self._scan_cancel.clear()
                self.last_scan_folder = str(root)
                self._start('scan', self._scan, (root, identity), {'folder': str(root), 'checked': 0,
                                                                   'indexed': 0, 'unreadable': 0})
                return None
        self._mark_offline(offline_root, require_idle=True)
        return FOLDER_UNAVAILABLE

    def cancel_scan(self):
        with self.lock:
            if self.progress and self.progress['phase'] == 'scan':
                self._scan_cancel.set()

    def remove_folder(self, root):
        checkpoint = json.loads(self.store.settings.get_setting(SCAN_CHECKPOINT) or '{}')
        with self.lock:
            if self.progress is not None:
                return 'Wait for the current Local music task to finish.'
            snapshot = self._published[0].copy()
            folders = snapshot.get('folders', {}).copy()
            if folders.pop(root, None) is None:
                return None
            self._auto_scan_queue = [queued for queued in self._auto_scan_queue if queued != root]
            self._folder_dir_mtimes.pop(root, None)
            self._folder_full_check_at.pop(root, None)
            snapshot['folders'] = folders
            if not folders:
                snapshot.pop('configured_at', None)
        self._publish(snapshot, finish_scan=checkpoint.get('root') == root)
        with self.lock:
            self.last_failure = None
            self.last_scan_folder = None
        self._schedule_retry()
        return None

    def _scan(self, root, root_identity):
        snapshot = self.snapshot
        root_name = str(root)
        checkpoint = {}
        checked = []
        checkpoint_count = 0
        checkpoint_at = time.monotonic()

        def record_checked(row):
            nonlocal checkpoint_count, checkpoint_at
            checked.append(row)
            if (len(checked) - checkpoint_count >= SCAN_CHECKPOINT_INTERVAL
                    and time.monotonic() - checkpoint_at >= SCAN_CHECKPOINT_SECONDS):
                self._checkpoint_scan(root_name, root_identity, checked)
                checkpoint_count = len(checked)
                checkpoint_at = time.monotonic()

        def report(summary):
            self.progress = {'phase': 'scan', **summary}

        completed = None
        try:
            checkpoint = json.loads(self.store.settings.get_setting(SCAN_CHECKPOINT) or '{}')
            completed = local_scan.scan_folder(root, root_identity, snapshot, checkpoint,
                cancelled=lambda: self.stopping() or self._scan_cancel.is_set(),
                report=report, checked=record_checked, now=self.now)
        except Exception:
            logger.info('Local music folder scan could not finish: %s', root, exc_info=True)
            self.last_failure = 'scan'
        finally:
            self._finish_scan(completed, root_name, root_identity, checked,
                              finish_scan=checkpoint_count > 0 or checkpoint.get('root') == root_name)

    def _finish_scan(self, completed, root_name, root_identity, checked, *, finish_scan):
        try:
            cancelled = self._scan_cancel.is_set()
            stopping = self.stopping()
            if completed is not None and not (cancelled or stopping):
                current = self.snapshot
                for identity, row in current.get('files', {}).items():
                    if 'metadata' not in row:
                        continue
                    collection = completed['files'] if identity in completed['files'] else completed['missing_files']
                    collection[identity] = {**collection.get(identity, row), 'metadata': row['metadata']}
                completed.pop('identity_retry', None)
                if retry := current.get('identity_retry'):
                    completed['identity_retry'] = retry
                # Keep older files playable and the checkpoint intact until
                # the final snapshot. Publish positive changes in short turns.
                additions = [key for key, row in completed['files'].items() if current['files'].get(key) != row]
                for start in range(0, len(additions) - 16, 16):
                    keys = additions[start:start + 16]
                    files = {**current['files'], **{key: completed['files'][key] for key in keys}}
                    missing = {k: v for k, v in current.get('missing_files', {}).items() if k not in files}
                    folders = completed['folders'].copy()
                    indexed = sum(row['root'] == root_name for row in files.values())
                    folders[root_name] = {**folders[root_name], 'indexed': indexed}
                    partial = {**current, 'files': files, 'missing_files': missing, 'folders': folders}
                    self.store.tracks.publish_local_sources(partial, self.now(), previous=current)
                    # Carry any intervening listener edits preserved by the writer
                    # into the final publication as well.
                    for key in keys:
                        if key in partial['files']:
                            completed['files'][key] = partial['files'][key]
                        else:
                            completed['files'].pop(key)
                            completed['missing_files'][key] = partial['missing_files'][key]
                    current = partial
                    if self._scan_cancel.is_set() or self.stopping():
                        if checked:
                            self._checkpoint_scan(root_name, root_identity, checked)
                        if self._scan_cancel.is_set():
                            self.last_failure = 'scan_cancelled'
                        return
                self._publish(completed, finish_scan=finish_scan, previous_files=current)
            else:
                if cancelled:
                    with self.lock:
                        self.last_failure = 'scan_cancelled'
                elif not stopping:
                    self._mark_offline(root_name)
                if checked:
                    self._checkpoint_scan(root_name, root_identity, checked)
        except Exception:
            logger.exception('Could not save the local music scan')
            with self.lock:
                self.last_failure = 'scan'
        finally:
            with self.lock:
                self._scan_cancel.clear()
                self.progress = None
            self._start_next_auto_scan()
            self._schedule_retry()

    @finalizer
    def _checkpoint_scan(self, root, identity, files):
        self.store.settings.set_setting(SCAN_CHECKPOINT, json.dumps({'root': root, 'identity': identity, 'files': files}))

    @staticmethod
    def _file_current(root, row):
        try:
            with open_registered_audio(root, row):
                return True
        except OSError:
            logger.debug('Registered audio is unavailable: %s', row['file'], exc_info=True)
            return False

    def _identify(self, pending, epoch):
        local_music_identification.run_identification_batch(
            self, pending, epoch, retry_seconds=LOOKUP_RETRY_SECONDS,
            get_verified=verified_identification)

    def _finish_identification(self, results, epoch, retries, *, checked_unidentified=0):
        local_music_identification.finish_identification(
            self, results, epoch, retries, checked_unidentified=checked_unidentified,
            get_verified=verified_identification)

    @staticmethod
    def _catalog_review_input(row):
        return local_music_review.catalog_review_input(row, verified=verified_identification)

    def _find_catalog_candidates(self, identity, row, epoch):
        local_music_review.find_catalog_candidates(
            self, identity, row, epoch, verified=verified_identification)

    def _apply_identification(self, results, epoch):
        local_music_identification.apply_identification(self, results, epoch)

    def _identify_audio(self, root, row):
        return local_music_identification.identify_audio(self, root, row)
