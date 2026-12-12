"""Scan and identify audio in registered music folders."""

import json
import logging
import math
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
from threading import Event
import time
from uuid import NAMESPACE_URL, uuid4, uuid5

from yt_playlist.core.activity import WorkClosing, cancellable_work, check_stopping
from yt_playlist.core.domain_lock import DomainLock
from yt_playlist.core.worker_coordinator import checkpoint as worker_checkpoint, finalizer
from yt_playlist.core.local_source_policy import (
    SCAN_CHECKPOINT, artwork_url, confirmed_source, display_metadata, local_recordings,
    original_metadata, source_available, verified_identification,
)
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.library.local_audio_files import (
    AUDIO_FORMATS, LOOKUP_RETRY_SECONDS, file_revision, open_registered_audio)
from yt_playlist.library import local_filename_formats, local_identification, local_identification_fallback
from yt_playlist.providers import acoustid
from yt_playlist.util.navigation import album_url, artist_url, track_url


# Fix the demuxer to an audio container so a file named .mp3 cannot be
# interpreted as a playlist or a stream that opens other files.
UNSUPPORTED_AUDIO = frozenset({'.aif', '.aifc', '.aiff', '.alac', '.ape', '.dsf', '.mka', '.mpc', '.wma', '.wv'})
SCAN_CHECKPOINT_INTERVAL = 128
SCAN_CHECKPOINT_SECONDS = 15
IDENTIFICATION_CHECKPOINT_SECONDS = 15
ACOUSTID_REMINDER_DELAY = 86400
ACOUSTID_REMINDER_DISMISSED = 'acoustid_nudge_dismissed_at'
FOLDER_CHECK_SECONDS = 60
logger = logging.getLogger(__name__)
FOLDER_UNAVAILABLE = "This music folder is unavailable. Restore TuneConsole's folder access or reconnect its drive, then rescan."


def audio_files(root):
    def unavailable(error):
        raise error

    for directory, subdirs, filenames in os.walk(root, followlinks=False, onerror=unavailable):
        subdirs.sort()
        for name in sorted(filenames):
            path = Path(directory) / name
            if path.suffix.lower() in AUDIO_FORMATS or path.suffix.lower() in UNSUPPORTED_AUDIO:
                info = path.lstat()
                if stat.S_ISREG(info.st_mode):
                    yield path, info


def read_audio_tags(root, row, probe):
    if not probe:
        return {}
    path = Path(row['file'])
    demuxer = AUDIO_FORMATS[path.suffix.lower()][1]
    try:
        with open_registered_audio(root, row) as audio:
            fd = audio.fileno()
            result = subprocess.run([
                probe, '-v', 'error', '-protocol_whitelist', 'file', '-f', demuxer,
                '-show_entries', 'format=duration:format_tags:'
                'stream=index,codec_type,sample_rate,channels,channel_layout:stream_tags:stream_disposition=attached_pic',
                '-of', 'json', f'/dev/fd/{fd}',
            ], capture_output=True, check=True, timeout=5, pass_fds=(fd,))
            ufid = local_identification.id3_recording_tag(audio) if demuxer == 'mp3' else None
            if file_revision(os.fstat(fd)) != row['revision']:
                raise FileNotFoundError(path)
        details = json.loads(result.stdout)
        streams = [stream for stream in details.get('streams', ()) if stream.get('codec_type') == 'audio']
        if not streams:
            return None
        container = details.get('format', {})
        original_tags = {'stream': streams[0].get('tags', {}), 'container': container.get('tags', {})}
        tags = {key.casefold(): value.strip()[:1000]
                for key, value in {**original_tags['stream'], **original_tags['container']}.items()}
        if ufid:
            tags['ufid:http://musicbrainz.org'] = ufid
            original_tags['musicbrainz_ufid'] = ufid
        raw_duration = container.get('duration')
        duration = float(raw_duration) if raw_duration and raw_duration != 'N/A' else 0
        artwork = next((stream['index'] for stream in details['streams']
                        if stream.get('disposition', {}).get('attached_pic') == 1), None)
        return {**{key: tags.get(key, '') for key in ('title', 'artist', 'album')},
                'original_tags': original_tags,
                'recording_tag': local_identification.recording_tag(tags),
                'artwork_stream': artwork,
                'audio_layout': [streams[0].get(key) for key in ('sample_rate', 'channels', 'channel_layout')],
                'duration': round(duration) if math.isfinite(duration) and duration > 0 else 0}
    except (ValueError, subprocess.SubprocessError):
        logger.debug('Could not read local audio metadata for %s', path, exc_info=True)
        return None


def read_artwork(root, row):
    stream = row.get('artwork_stream')
    decoder = local_identification.audio_tool('ffmpeg')
    if stream is None or not decoder:
        return None
    demuxer = AUDIO_FORMATS[Path(row['file']).suffix.lower()][1]
    try:
        with open_registered_audio(root, row) as audio:
            fd = audio.fileno()
            result = subprocess.run([
                decoder, '-v', 'error', '-nostdin', '-max_alloc', '33554432', '-protocol_whitelist', 'file',
                '-f', demuxer, '-i', f'/dev/fd/{fd}', '-map', f'0:{stream}', '-frames:v', '1',
                '-vf', 'scale=512:512:force_original_aspect_ratio=decrease', '-c:v', 'mjpeg', '-threads', '1',
                '-f', 'image2pipe', 'pipe:1',
            ], capture_output=True, check=True, timeout=5, pass_fds=(fd,))
            if file_revision(os.fstat(fd)) == row['revision'] and result.stdout.startswith(b'\xff\xd8'):
                return result.stdout
    except (OSError, subprocess.SubprocessError):
        logger.debug('Could not read embedded artwork for %s', row['file'], exc_info=True)
    return None


def audio_digest(root, row, decoder):
    if not decoder:
        return None
    demuxer = AUDIO_FORMATS[Path(row['file']).suffix.lower()][1]
    try:
        with open_registered_audio(root, row) as audio:
            fd = audio.fileno()
            result = subprocess.run([
                decoder, '-v', 'error', '-xerror', '-nostdin', '-protocol_whitelist', 'file', '-f', demuxer,
                '-i', f'/dev/fd/{fd}', '-map', '0:a:0', '-c:a', 'pcm_f64le', '-f', 'hash', '-hash', 'sha256', 'pipe:1',
            ], capture_output=True, check=True, timeout=30, pass_fds=(fd,))
            if file_revision(os.fstat(fd)) != row['revision']:
                raise FileNotFoundError(row['file'])
        match = re.fullmatch(rb'SHA256=([a-f0-9]{64})\s*', result.stdout)
        return match[1].decode('ascii') if match else None
    except subprocess.SubprocessError:
        logger.debug('Could not hash local audio %s', row['file'], exc_info=True)
        return None


def _same_audio(previous, current):
    return (bool(previous.get('audio_digest')) and previous['audio_digest'] == current['audio_digest']
            and previous.get('audio_layout') == current.get('audio_layout')
            and previous.get('duration') == current.get('duration'))


def _retain_tag_rewrites(files, previous):
    # Tag editors can replace the inode. Prefer the old inode wherever it was found
    # before considering replacements at its old path.
    missing_paths = {row['file']: (identity, row) for identity, row in previous.items() if identity not in files}
    retained = {}
    for identity, row in files.items():
        if identity not in previous and (missing := missing_paths.get(row['file'])):
            old_id, old_row = missing
            if _same_audio(old_row, row):
                identity, row = old_id, {**old_row, **row}
        retained[identity] = row
    return retained


def _entity_id(kind, key):
    return 'local-' + uuid5(NAMESPACE_URL, f'tuneconsole:local-{kind}:{key}').hex


def _registered_files(snapshot):
    folders = snapshot.get('folders', {})
    return {identity: row for identity, row in snapshot.get('files', {}).items() if row['root'] in folders}


def _folder_available(root, folder):
    try:
        info = root.lstat()
        return (stat.S_ISDIR(info.st_mode) and os.access(root, os.R_OK | os.X_OK)
                and ('identity' not in folder or folder['identity'] == file_revision(info)[:2]))
    except OSError:
        return False


def _recording_entries(entries):
    recordings = {}
    for entry in entries:
        reference = entry['recordingReference']
        previous = recordings.get(reference)
        if previous is None or (entry['available'] and not previous['available']):
            recordings[reference] = entry
    return list(recordings.values())


def _catalog(snapshot, *, previous=None, catalog=None, shared=None):
    """Cache file presentation, rebuilding only changed sources and their groups.

    The database remains authoritative. This cache avoids rebuilding every file
    and artist when one file's tags or recording evidence changes.
    """
    if shared is None:
        shared = {}
    before = ({identity: (row, origin, match) for identity, row, origin, match in local_recordings(previous)}
              if previous is not None else {})
    tracks = dict(catalog['tracks']) if catalog else {}
    changed = set(tracks)
    active = set()
    for media_id, row, origin, match in local_recordings(snapshot):
        active.add(media_id)
        if (before.get(media_id) == (row, origin, match)
                and (catalog or {}).get('shared', {}).get(media_id) == shared.get(media_id)
                and previous['folders'][row['root']] == snapshot['folders'][row['root']]):
            changed.discard(media_id)
            continue
        changed.add(media_id)
        reference = match['recording_id'] if match else origin
        display = {**display_metadata(row), **shared.get(media_id, {}), **row.get('metadata', {})}
        recording = display.pop('recording_id', None)
        artist, album = display['artist'], display['album']
        entry = {'source': 'local', 'localId': media_id, 'mediaUrl': f'/local-audio/{media_id}', 'href': track_url(media_id),
                 **display, 'thumbnail': artwork_url(media_id, row) or display.get('thumbnail', ''),
                 'recordingReference': reference,
                 'recordingId': recording,
                 'available': source_available(row, snapshot['folders'][row['root']]),
                 'duration': row.get('duration', 0)}
        if artist:
            artist_id = _entity_id('artist', artist.casefold())
            entry['artistHref'] = artist_url(artist_id)
        if album:
            album_id = _entity_id('album', (artist.casefold(), album.casefold()))
            entry['albumHref'] = album_url(album_id)
        tracks[media_id] = {**entry, 'entry': entry, 'identification': match, 'originalReference': origin,
                           '_artist_id': artist_id if artist else None}
    for identity in tracks.keys() - active:
        changed.add(identity)
        tracks.pop(identity)
    affected = [source for identity in changed for source in
                (tracks.get(identity), (catalog or {}).get('tracks', {}).get(identity)) if source]
    artist_ids = {source['_artist_id'] for source in affected} - {None}
    references = {source[field] for source in affected for field in ('recordingReference', 'originalReference')}
    artists = {key: group for key, group in (catalog or {}).get('artists', {}).items() if key not in artist_ids}
    copies = {key: identities for key, identities in (catalog or {}).get('copies', {}).items() if key not in references}
    for source in tracks.values():
        entry, artist_id = source['entry'], source['_artist_id']
        if artist_id in artist_ids:
            artists.setdefault(artist_id, {'id': artist_id, 'artist': source['artist'], 'entries': []})[
                'entries'].append(entry)
        for reference in {source['recordingReference'], source['originalReference']} & references:
            copies.setdefault(reference, []).append(source['localId'])
    for identity in artist_ids & artists.keys():
        group = artists[identity]
        group['entries'] = _recording_entries(group['entries'])
    return {'tracks': tracks, 'artists': artists, 'copies': copies, 'shared': shared,
            'entries': _recording_entries(track['entry'] for track in tracks.values() if track['available'])}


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
        self._published = stored, _catalog(stored, shared=store.tracks.local_display_metadata())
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

    @property
    def snapshot(self):
        # Catalog imports can associate a file while Local music is already open.
        # Refresh the file facts with the same cached revision check as its art.
        self.catalog
        return self._published[0]

    @property
    def catalog(self):
        with self.lock:
            snapshot, catalog = self._published
        shared = self.store.tracks.local_display_metadata()
        if catalog.get('shared') is shared:
            return catalog
        stored = self.store.tracks.load_local_music(self.now())
        updated = _catalog(stored, previous=snapshot, catalog=catalog, shared=shared)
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
        return self.store.tracks.repository.local_play_counts()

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

    def setup_status(self):
        snapshot = self.snapshot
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

    def local_tracks(self):
        catalog, snapshot = self.catalog, self.snapshot
        folders = snapshot.get('folders', {})
        configured = acoustid.configured(self.store.settings)
        for identity, row in _registered_files(snapshot).items():
            match = catalog['tracks'].get(identity)
            metadata = {**display_metadata(row), **catalog['shared'].get(identity, {})}
            root, file = Path(row['root']), Path(row['file'])
            folder = root.name or root.anchor
            if file.parent != Path('.'):
                folder = str(Path(folder) / file.parent)
            reason = self._identity_reason(row, snapshot, configured)
            yield {'id': identity, **metadata, 'folder': folder, 'path': str(root / file), 'file': file.name,
                   'duration': row.get('duration') or 0, 'identified': reason == 'identified',
                   'reason': reason,
                   'available': source_available(row, folders[row['root']]),
                   'entry': match['entry'] if match else {
                       'source': 'local', 'localId': identity,
                       'mediaUrl': f'/local-audio/{identity}', 'href': '/library/local',
                       **metadata, 'thumbnail': artwork_url(identity, row),
                   }}

    @staticmethod
    def _identity_reason(row, snapshot, configured):
        if verified_identification(row) or confirmed_source(row):
            return 'identified'
        if row.get('probe_pending'):
            return 'file_changed'
        if not row.get('duration'):
            return 'fingerprint_unavailable'
        if not configured:
            return 'key_needed'
        evidence = row.get('identity_evidence')
        if evidence and evidence['reason'] != 'metadata_pending':
            return evidence['reason']
        provider = 'musicbrainz' if evidence else 'acoustid'
        if snapshot.get('identity_retry', {}).get(provider):
            return f'{provider}_deferred'
        return 'metadata_pending' if evidence else 'fingerprint_pending'

    def identity_review(self, identity):
        snapshot = self.snapshot
        row = snapshot.get('files', {}).get(identity)
        if row is None or row['root'] not in snapshot.get('folders', {}):
            return None
        evidence = row.get('identity_evidence', {})
        patterns = local_filename_formats.enabled(local_filename_formats.load(self.store.settings))
        file = {**display_metadata(row), 'duration': row.get('duration'),
                'tagged': local_filename_formats.tagged(row), 'original_tags': row.get('original_tags', {}),
                'title_source': 'File tags' if local_filename_formats.tagged(row) else 'File name'}
        if evidence.get('candidates'):
            known = self.store.tracks.recording_review_metadata(
                [candidate['recording_id'] for candidate in evidence['candidates']])
            filename = not local_filename_formats.tagged(row)
            evidence = {**evidence, 'candidates': [
                {**candidate, 'known': known.get(candidate['recording_id'], {}),
                 'differences': local_identification.candidate_comparison(
                     candidate, file, filename=filename, patterns=patterns),
                 'artist_conflict': local_identification.filename_artist_conflict(
                     candidate, file, filename=filename, patterns=patterns),
                 'details_pending': local_identification.candidate_metadata_pending(candidate),
                 'duration_conflict': local_identification.candidate_duration_conflict(candidate, row.get('duration')),
                 'reviewable': local_identification.reviewable(candidate, evidence, duration=row.get('duration'))}
                for candidate in evidence['candidates']]}
        match = verified_identification(row)
        source_match = confirmed_source(row)
        # Catalog versions help the listener compare recordings. The
        # metadata query never changes its identity or authorizes source reuse.
        if match:
            inputs, catalog_candidates = self._catalog_reviews.get(identity, (None, []))
            if inputs != self._catalog_review_input(row):
                catalog_candidates = []
        else:
            catalog_candidates = [] if source_match else self.store.tracks.local_catalog_review_candidates(
                [(file['title'], file['artist']),
                 *((candidate.get('title'), candidate.get('artist'))
                   for candidate in evidence.get('candidates', ()))], row.get('duration'))
        reason = self._identity_reason(row, snapshot, acoustid.configured(self.store.settings))
        provider = 'musicbrainz' if evidence else 'acoustid'
        retry = snapshot.get('identity_retry', {}).get(provider, {})
        review_candidates = [candidate for candidate in evidence.get('candidates', ())
                             if candidate['reviewable']
                             and candidate['recording_id'] not in row.get('rejected_recordings', ())
                             and candidate.get('metadata_status') != 'missing_metadata']
        review_candidates.sort(key=lambda candidate: local_identification.filename_candidate_rank(
            candidate, row, patterns=patterns) or (3, 3, float('inf')))
        return {**display_metadata(row), 'id': identity, 'reason': reason, 'evidence': evidence, 'file': file,
                'review_candidates': review_candidates,
                'file_playback': self.catalog['tracks'].get(identity, {}).get('entry'),
                'catalog_candidates': catalog_candidates,
                'match': match, 'source_match': source_match, 'rejected': row.get('rejected_recordings', ()),
                'can_undo': 'identity_review' in row, 'can_retry': bool(retry),
                'token': row.get('review_token', str(row['revision'][-1]))}

    def review_identity(self, identity, token, action, reference):
        review = self.identity_review(identity)
        if review is None or review['token'] != token:
            return False
        patterns = local_filename_formats.enabled(local_filename_formats.load(self.store.settings))
        with self.lock:
            if self.progress:
                return False
            snapshot = self._published[0]
            files = snapshot['files']
            row = files.get(identity)
            if row is None or row.get('review_token', str(row['revision'][-1])) != token:
                return False
            updated = {**row, 'review_token': uuid4().hex}
            keys = ('identification', 'source_association', 'identity_evidence', 'rejected_recordings')
            evidence = row.get('identity_evidence', {})
            match = review['match']
            if action == 'undo' and review['can_undo']:
                for key in keys:
                    updated.pop(key, None)
                updated.update(updated.pop('identity_review'))
            elif action == 'retry' and review['can_retry']:
                retries = snapshot['identity_retry'].copy()
                retries.pop('musicbrainz' if evidence else 'acoustid')
                snapshot = {**snapshot, 'identity_retry': retries}
            elif action == 'unlink_source':
                if not review['source_match'] or review['source_match']['video_id'] != reference:
                    return False
                updated['identity_review'] = {key: row[key] for key in keys if key in row}
                updated.pop('source_association', None)
            elif action in ('confirm', 'confirm_conflict', 'reject', 'unlink'):
                candidate = next((item for item in evidence.get('candidates', ())
                                  if item['recording_id'] == reference), None)
                artist_conflict = candidate is not None and local_identification.filename_artist_conflict(
                    candidate, review['file'], filename=not local_filename_formats.tagged(row), patterns=patterns)
                if action == 'unlink':
                    if not match or match['recording_id'] != reference:
                        return False
                elif (match or review['source_match'] or candidate is None or reference in review['rejected']
                      or (action in ('confirm', 'confirm_conflict') and (
                          not local_identification.reviewable(candidate, evidence, duration=row.get('duration'))
                          or (action == 'confirm_conflict') != artist_conflict))):
                    return False
                updated['identity_review'] = {key: row[key] for key in keys if key in row}
                updated.pop('identification', None)
                if action in ('confirm', 'confirm_conflict'):
                    raw_conflict = local_identification.filename_artist_conflict(
                        candidate, row, filename=not local_filename_formats.tagged(row), patterns=patterns)
                    updated['identity_evidence'] = {
                        **evidence, 'reason': 'metadata_pending', 'selected': reference,
                        'artist_conflict_confirmed': reference if raw_conflict else None}
                else:
                    updated['rejected_recordings'] = [*review['rejected'], reference]
                    updated['identity_evidence'] = {**evidence, 'reason': 'rejected', 'selected': None}
            else:
                return False
            next_snapshot = {**snapshot, 'files': {**files, identity: updated}}
        self._publish(next_snapshot)
        self._schedule_retry()
        return True

    def metadata(self, identity):
        snapshot = self.snapshot
        row = snapshot.get('files', {}).get(identity)
        if row is not None and row['root'] in snapshot.get('folders', {}):
            original = original_metadata(row)
            return {**original, **row.get('metadata', {}),
                    **{f'orig_{field}': value for field, value in original.items()}}
        return None

    def edit_metadata(self, identity, metadata):
        if self.metadata(identity) is None:
            return False
        with self.lock:
            snapshot = self._published[0]
            files = snapshot['files']
            row = files.get(identity)
            if row is None or row['root'] not in snapshot.get('folders', {}):
                return False
            original = original_metadata(row)
            values = {field: value for field, value in {**row.get('metadata', {}), **metadata}.items()
                      if value != original[field]}
            updated = {**row, 'metadata': values}
            if updated == row:
                return True
            next_snapshot = {**snapshot, 'files': {**files, identity: updated}}
        self._publish(next_snapshot)
        # After association, recording selections also serve the YouTube
        # copy. A local edit must use the same metadata owner as Track Info.
        recording = self.store.tracks.recording_for_source(identity)
        self.store.tracks.update_recording_metadata(recording, metadata)
        self._schedule_retry()
        return True

    def has_folders(self):
        # Folder registration is published with every folder mutation. Navigation
        # needs no track metadata refresh or filesystem inspection.
        return bool(self._published[0].get('folders'))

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
                    for path, info in audio_files(Path(root)):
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
                            continue
            except OSError:
                self._mark_offline(root)
                continue
            self._queue_auto_scan(root)

    @finalizer
    def _queue_auto_scan(self, root):
        with self.lock:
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
        configured_at = self.snapshot.get('configured_at')
        if configured_at is None or now - configured_at < ACOUSTID_REMINDER_DELAY or acoustid.configured(settings):
            return False
        return not settings.get_setting(ACOUSTID_REMINDER_DISMISSED)

    def _publish(self, snapshot, *, finish_scan=False, previous_files=None):
        with self.lock:
            previous = self._published[0] if hasattr(self, '_published') else None
            previous_catalog = self._published[1] if previous is not None else None
        snapshot = self.store.tracks.publish_local_music(
            snapshot, self.now(), finish_scan=finish_scan, previous=previous_files or previous) or snapshot
        shared = self.store.tracks.local_display_metadata()
        catalog = _catalog(snapshot, previous=previous, catalog=previous_catalog, shared=shared)
        with self.lock:
            if previous is None or self._published[0] is previous:
                self._published = snapshot, catalog
                valid = snapshot.get('files', {}).keys()
                if self._catalog_reviews:
                    self._catalog_reviews = {k: v for k, v in self._catalog_reviews.items() if k in valid}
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
        with self.lock:
            if (self.progress or self._identification_active or self.stopping() or not self.work.accepting):
                return
        pending_all = list(self._pending_identification())
        reschedule = False
        with self.lock:
            if (self.progress or self._identification_active or self.stopping() or not self.work.accepting):
                return
            now = self.now()
            pending = [(identity, row) for identity, row, deadline in pending_all
                       if deadline is not None and deadline <= now]
            if pending:
                # Prioritize genuinely unidentified files ahead of post-identification
                # follow-up work (release-detail backfill, catalog review candidates,
                # or background audio verification of recording_metadata associations).
                pending.sort(key=lambda item: not self._is_unidentified(item[1]))
                unidentified_count = sum(1 for _, row in pending if self._is_unidentified(row))
                if unidentified_count:
                    batch = self._identification_batch
                    if batch is None or batch['epoch'] != self._identity_epoch:
                        batch = {'epoch': self._identity_epoch, 'checked': 0, 'total': unidentified_count}
                    else:
                        batch = {**batch, 'total': max(batch['total'], batch['checked'] + unidentified_count)}
                    self._identification_batch = batch
                    self.identification_progress = {'checked': batch['checked'], 'total': batch['total']}
                else:
                    self._identification_batch = None
                    self.identification_progress = None
                self._identification_active = True
                try:
                    self.work.start_worker(self._identify, args=(pending[:1], self._identity_epoch),
                                           name='local music identification', worker='local_identification')
                except WorkClosing:
                    self._identification_active = False
                    self._identification_batch = None
                    self.identification_progress = None
                except RuntimeError:
                    self._identification_active = False
                    self._identification_batch = None
                    self.identification_progress = None
                    if self.work.accepting:
                        raise
            else:
                self._identification_batch = None
                self.identification_progress = None
                reschedule = True
        if reschedule:
            with self.lock:
                self._pending_for_retry = pending_all
            self._schedule_retry()

    def _pending_identification(self):
        with self.lock:
            snapshot = self._published[0]
            catalog_reviews = dict(self._catalog_reviews)
        folders = snapshot.get('folders', {})
        retries = snapshot.get('identity_retry', {})
        patterns = local_filename_formats.enabled(local_filename_formats.load(self.store.settings))
        acoustid_ready = acoustid.configured(self.store.settings)
        for identity, row in _registered_files(snapshot).items():
            if not row.get('duration') or not source_available(row, folders[row['root']]):
                continue
            if verified_identification(row):
                if 'release_details' not in row['identification']:
                    yield identity, row, retries.get('musicbrainz', {}).get('at', 0)
                    continue
                inputs = self._catalog_review_input(row)
                if catalog_reviews.get(identity, (None,))[0] != inputs:
                    yield identity, row, retries.get('catalog', {}).get('at', 0)
                continue
            association = confirmed_source(row)
            # A names-and-duration catalog link does not identify the file's
            # audio. Let its independent AcoustID/MusicBrainz work continue.
            if association and association.get('basis') != 'recording_metadata':
                continue
            if not acoustid_ready:
                continue
            saved_evidence = row.get('identity_evidence')
            evidence = local_identification.reconsider_evidence(saved_evidence, row) if saved_evidence else None
            policy_pending = evidence != saved_evidence
            fallback = evidence.get('fallback', {}) if evidence else {}
            if evidence and (evidence['reason'] in ('no_match', 'metadata_duration')
                             or (fallback and not fallback.get('complete'))):
                if local_identification_fallback.pending(evidence, settings=self.store.settings):
                    deadline = fallback.get('retry_at', 0)
                    if fallback.get('waiting_for_youtube') and self.youtube() is None:
                        deadline = None
                    yield identity, row, deadline
                continue
            filename_pending = bool(evidence and evidence['reason'] in ('ambiguous', 'weak_match') and (
                evidence.get('filename_matcher') != local_identification.FILENAME_MATCHER_VERSION
                or evidence.get('filename_formats') != patterns))
            if (evidence is None or policy_pending or evidence['reason'] == 'metadata_pending' or filename_pending
                    or local_identification.review_metadata_pending(evidence)):
                provider = 'musicbrainz' if evidence else 'acoustid'
                deadline = retries.get(provider, {}).get('at', 0)
                if evidence and evidence['reason'] != 'metadata_pending' and not filename_pending and deadline is not None:
                    deadline = max(deadline, local_identification.review_metadata_retry_at(evidence))
                yield identity, row, deadline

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
        summary = {key: value for key, value in self.progress.items() if key != 'phase'}
        snapshot = self.snapshot
        root_name = str(root)
        all_files = snapshot.get('files', {})
        missing = snapshot.get('missing_files', {})
        previous = {identity: row for collection in (missing, all_files) for identity, row in collection.items()
                    if row['root'] == root_name}
        prior_paths = {row['file']: identity for identity, row in previous.items() if identity in all_files}
        by_inode = {tuple(row['revision'][:2]): (identity, row)
                    for identity, row in previous.items() if row.get('revision')}
        probe = local_identification.audio_tool('ffprobe')
        decoder = local_identification.audio_tool('ffmpeg')
        files = {}
        checkpoint = {}
        checked = []
        checkpoint_count = 0
        checkpoint_at = time.monotonic()
        unreadable_files = []
        unsupported_files = []
        pending_probes = set()
        seen = set()
        completed = None
        try:
            checkpoint = json.loads(self.store.settings.get_setting(SCAN_CHECKPOINT) or '{}')
            resumed = ({tuple(row['revision']): row for row in checkpoint['files']}
                       if (checkpoint.get('root'), checkpoint.get('identity')) == (root_name, root_identity) else {})
            root_before = root.stat()
            if file_revision(root_before)[:2] != root_identity:
                raise OSError('Music folder changed before the scan')
            for path, info in audio_files(root):
                worker_checkpoint()
                if self.stopping() or self._scan_cancel.is_set():
                    return
                revision = file_revision(info)
                inode = tuple(revision[:2])
                if inode in seen:
                    continue
                summary['checked'] += 1
                name = str(path.relative_to(root))
                if path.suffix.lower() in UNSUPPORTED_AUDIO:
                    unsupported_files.append(name)
                    continue
                old_id, cached = by_inode.get(inode, (None, None))
                if cached and cached['revision'] == revision:
                    media_id, row = old_id, {**cached, 'file': name}
                    row.pop('probe_pending', None)
                    if probe and ('original_tags' not in row or 'artwork_stream' not in row):
                        tags = read_audio_tags(root, row, probe)
                        if tags:
                            row['original_tags'] = tags.get('original_tags', {})
                            row['artwork_stream'] = tags.get('artwork_stream')
                            row.update((key, tags[key]) for key in ('recording_tag', 'audio_layout') if key in tags)
                    if not row.get('audio_digest'):
                        if self._scan_cancel.is_set():
                            return
                        row['audio_digest'] = audio_digest(root, row, decoder)
                else:
                    row = resumed.get(tuple(revision))
                    if row is not None:
                        row = {**row, 'file': name}
                        if not row['tagged']:
                            row['title'] = path.stem
                    else:
                        row = {'root': root_name, 'file': name, 'revision': revision}
                        tags = read_audio_tags(root, row, probe)
                        if tags is None:
                            existing_id = old_id if old_id in all_files else prior_paths.get(name)
                            if existing_id is not None:
                                pending_probes.add(existing_id)
                            unreadable_files.append(name)
                            summary['unreadable'] += 1
                            self.progress = {'phase': 'scan', **summary}
                            continue
                        row.update(tags, title=tags.get('title') or path.stem,
                                   tagged=bool(tags.get('title') or tags.get('artist')))
                        row.setdefault('artwork_stream', None)
                        if tags:
                            row.setdefault('original_tags', {})
                        if self._scan_cancel.is_set():
                            return
                        row['audio_digest'] = audio_digest(root, row, decoder)
                        existing_id = old_id if old_id in all_files else prior_paths.get(name)
                        if (row['audio_digest'] is None and existing_id is not None
                                and previous[existing_id].get('audio_digest')):
                            pending_probes.add(existing_id)
                            unreadable_files.append(name)
                            summary['unreadable'] += 1
                            continue
                    checked.append(row)
                    if (len(checked) - checkpoint_count >= SCAN_CHECKPOINT_INTERVAL
                            and time.monotonic() - checkpoint_at >= SCAN_CHECKPOINT_SECONDS):
                        self._checkpoint_scan(root_name, root_identity, checked)
                        checkpoint_count = len(checked)
                        checkpoint_at = time.monotonic()
                    if cached and _same_audio(cached, row):
                        media_id, row = old_id, {**cached, **row}
                    else:
                        media_id = _entity_id('audio', (root_name, revision))
                seen.add(inode)
                files[media_id] = row
                summary['indexed'] = len(files)
                self.progress = {'phase': 'scan', **summary}
            if not os.path.samestat(root_before, root.stat()):
                raise OSError('Music folder changed during the scan')
            retained = _retain_tag_rewrites(files, previous)
            for identity, row in retained.items():
                row.pop('probe_pending', None)
                prior = previous.get(identity)
                if (prior and row.get('source_association') and row['revision'] != prior['revision']
                        and _same_audio(prior, row)):
                    row['source_association'] = {**row['source_association'], 'revision': row['revision']}
                if row.get('identity_evidence', {}).get('reason') in ('file_changed', 'fingerprint_unavailable'):
                    row.pop('identity_evidence')
            # A failed probe cannot verify a changed file or establish that the old source is gone.
            for identity in pending_probes.difference(retained):
                retained[identity] = {**all_files[identity], 'probe_pending': True}
            folders = {**snapshot.get('folders', {}), root_name: {
                'identity': root_identity, 'indexed': len(retained), 'unreadable_files': unreadable_files,
                'unsupported_files': unsupported_files,
            }}
            completed = {**snapshot, 'folders': folders,
                         'files': {**{identity: row for identity, row in all_files.items() if identity not in previous},
                                   **retained},
                         'missing_files': {**{identity: row for identity, row in missing.items()
                                              if identity not in retained},
                                           **{identity: row for identity, row in previous.items()
                                              if identity not in retained and any(row.get(key) for key in
                                                  ('identification', 'source_association', 'rejected_recordings',
                                                   'metadata'))}},
                         'configured_at': snapshot.get('configured_at', self.now())}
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
        results = {}
        started = time.monotonic()
        retries = self.snapshot.get('identity_retry', {}).copy()
        blocked = set()
        checked_unidentified = 0

        def attempt(provider, lookup):
            try:
                result = lookup()
            except IntegrationUnavailable as error:
                logger.info('Local recording lookup deferred: %s', error)
                at = self.now() + LOOKUP_RETRY_SECONDS
                if math.isfinite(error.retry_at):
                    at = max(at, error.retry_at)
                retries[provider] = {'at': at}
                blocked.add(provider)
                return None
            retries.pop(provider, None)
            return result

        try:
            with cancellable_work(self.stopping):
                for index, (identity, row) in enumerate(pending, start=1):
                    worker_checkpoint()
                    check_stopping()
                    if self.progress or epoch != self._identity_epoch:
                        break
                    root = Path(row['root'])
                    if not self._file_current(root, row):
                        self.observe_unavailable_folder(row['root'])
                        if self.snapshot['folders'].get(row['root'], {}).get('available', True):
                            results[identity] = row, {'identity_evidence': {'reason': 'file_changed'}}
                        continue
                    if verified_identification(row):
                        if 'release_details' not in row['identification']:
                            metadata_at = retries.get('musicbrainz', {}).get('at', 0)
                            if 'musicbrainz' in blocked or metadata_at > self.now():
                                continue
                            refreshed = attempt('musicbrainz', lambda: local_identification.complete_verified_metadata(
                                row['identification'], store=self.store))
                            if not self._file_current(root, row):
                                results[identity] = row, {'identity_evidence': {'reason': 'file_changed'}}
                            elif refreshed is not None:
                                results[identity] = row, {'identification': refreshed}
                        else:
                            self._find_catalog_candidates(identity, row, epoch)
                        if time.monotonic() - started >= IDENTIFICATION_CHECKPOINT_SECONDS:
                            self._apply_identification(results, epoch)
                            results.clear()
                            started = time.monotonic()
                        continue
                    evidence = row.get('identity_evidence')
                    if evidence is None and 'acoustid' not in blocked:
                        evidence = attempt('acoustid', lambda: self._identify_audio(root, row))
                    if evidence is None:
                        continue
                    evidence = local_identification.reconsider_evidence(evidence, row)
                    result = {'identity_evidence': evidence}
                    fallback = evidence.get('fallback', {})
                    metadata_at = retries.get('musicbrainz', {}).get('at', self.now())
                    if evidence['reason'] in ('no_match', 'metadata_duration') or (fallback and not fallback.get('complete')):
                        result = local_identification_fallback.resolve(self, row, evidence)
                    elif ('musicbrainz' not in blocked and metadata_at is not None and metadata_at <= self.now()):
                        if evidence['reason'] == 'metadata_pending':
                            result = attempt('musicbrainz', lambda: local_identification.resolve_evidence(
                                evidence, row, store=self.store, now=self.now())) or result
                        elif (evidence['reason'] in ('ambiguous', 'weak_match')
                              or local_identification.review_metadata_pending(evidence)):
                            result = attempt('musicbrainz', lambda: local_identification.resolve_ambiguous_evidence(
                                evidence, row, store=self.store, now=self.now())) or result
                    if result['identity_evidence']['reason'] == 'metadata_duration':
                        result = local_identification_fallback.resolve(self, row, result['identity_evidence'])
                    if not self._file_current(root, row):
                        result = {'identity_evidence': {'reason': 'file_changed'}}
                    if result.get('identification') or result['identity_evidence'] != row.get('identity_evidence'):
                        results[identity] = row, result
                    if self._is_unidentified(row):
                        checked_unidentified += 1
                        with self.lock:
                            batch = self._identification_batch
                            if batch is not None and batch['epoch'] == epoch:
                                checked = min(batch['total'], batch['checked'] + checked_unidentified)
                                self.identification_progress = {'checked': checked, 'total': batch['total']}
                    if time.monotonic() - started >= IDENTIFICATION_CHECKPOINT_SECONDS:
                        self._apply_identification(results, epoch)
                        results.clear()
                        started = time.monotonic()
        except WorkClosing:
            pass
        except Exception:
            logger.exception('Local music identification could not finish')
            for provider in ('acoustid', 'musicbrainz', 'catalog'):
                retries[provider] = {'at': max(self.now() + LOOKUP_RETRY_SECONDS,
                                             retries.get(provider, {}).get('at', 0))}
        finally:
            self._finish_identification(results, epoch, retries, checked_unidentified=checked_unidentified)

    def _finish_identification(self, results, epoch, retries, *, checked_unidentified=0):
        pending_items = None
        try:
            self._apply_identification(results, epoch)
            with self.lock:
                still_active = epoch == self._identity_epoch and not self.progress and not self.stopping()
            if still_active:
                pending_items = list(self._pending_identification())
                pending_providers = {'musicbrainz' if verified_identification(row)
                                     and 'release_details' not in row['identification'] else
                                     'catalog' if verified_identification(row) else
                                     'musicbrainz' if row.get('identity_evidence') else 'acoustid'
                                     for _, row, _ in pending_items}
                if self._save_identity_retry({provider: retry for provider, retry in retries.items()
                                              if provider in pending_providers}):
                    pending_items = list(self._pending_identification())
        except Exception:
            logger.exception('Could not save local music identification')
        finally:
            if pending_items is None:
                pending_items = list(self._pending_identification())
            now = self.now()
            with self.lock:
                self._identification_active = False
                more_unidentified = (
                    epoch == self._identity_epoch and not self.progress and not self.stopping()
                    and self.work.accepting
                    and any(deadline is not None and deadline <= now and self._is_unidentified(row)
                            for _, row, deadline in pending_items)
                )
                batch = self._identification_batch
                if more_unidentified and batch is not None and batch['epoch'] == epoch:
                    batch['checked'] = min(batch['total'], batch['checked'] + checked_unidentified)
                    self.identification_progress = {'checked': batch['checked'], 'total': batch['total']}
                else:
                    self._identification_batch = None
                    self.identification_progress = None
                self._pending_for_retry = pending_items
            self._schedule_retry()

    @staticmethod
    def _catalog_review_input(row):
        metadata = display_metadata(row)
        return (verified_identification(row)['recording_id'], tuple(row['revision']),
                metadata['title'], metadata['artist'], row.get('duration'))

    def _find_catalog_candidates(self, identity, row, epoch):
        # Identification has already published a usable local recording. Metadata
        # This broader search lists versions for review. Exact metadata copies
        # have already been associated by the catalog publication path.
        inputs = self._catalog_review_input(row)
        candidates = self.store.tracks.local_catalog_review_candidates(
            [(inputs[2], inputs[3])], inputs[4], identified=True)
        with self.lock:
            snapshot = self._published[0]
            current = snapshot.get('files', {}).get(identity)
            if (not self.progress and epoch == self._identity_epoch and current
                    and current['root'] in snapshot['folders'] and verified_identification(current)
                    and self._catalog_review_input(current) == inputs):
                self._catalog_reviews[identity] = inputs, candidates
                self.library_revision = uuid4().hex

    def _apply_identification(self, results, epoch):
        with self.lock:
            if not results or self.progress or epoch != self._identity_epoch:
                return
        snapshot = self.snapshot
        files = snapshot['files'].copy()
        for identity, (previous, result) in results.items():
            row = files.get(identity)
            if (row and row['root'] in snapshot['folders'] and row['revision'] == previous['revision']
                    and row.get('review_token') == previous.get('review_token')):
                files[identity] = {**row, **result, 'review_token': uuid4().hex}
        if files != snapshot['files']:
            self._publish({**snapshot, 'files': files}, previous_files=snapshot)

    def _identify_audio(self, root, row):
        try:
            with open_registered_audio(root, row) as audio:
                demuxer = AUDIO_FORMATS[Path(row['file']).suffix.lower()][1]
                encoded = local_identification.fingerprint(audio, demuxer)
        except (OSError, subprocess.SubprocessError):
            logger.info('Could not fingerprint local audio %s', row['file'], exc_info=True)
            encoded = None
        return (local_identification.acoustic_evidence(encoded, row, store=self.store) if encoded
                else {'reason': 'fingerprint_unavailable'})
