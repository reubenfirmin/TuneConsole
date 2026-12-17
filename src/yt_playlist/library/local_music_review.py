"""Identity review, metadata editing, and catalog review helpers for Local Music."""

from pathlib import Path
from uuid import uuid4

from yt_playlist.core.local_source_policy import (
    artwork_url,
    confirmed_source,
    display_metadata,
    original_metadata,
    source_available,
    verified_identification,
)
from yt_playlist.library import local_filename_formats, local_identification


def registered_files(snapshot):
    folders = snapshot.get('folders', {})
    return {identity: row for identity, row in snapshot.get('files', {}).items() if row['root'] in folders}


def identity_reason(row, snapshot, configured, *, verified=verified_identification, confirmed=confirmed_source):
    if verified(row) or confirmed(row):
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


def local_track_rows(catalog, snapshot, configured, *, verified=verified_identification,
                     confirmed=confirmed_source, is_available=source_available):
    folders = snapshot.get('folders', {})
    for identity, row in registered_files(snapshot).items():
        match = catalog['tracks'].get(identity)
        metadata = {**display_metadata(row), **catalog['shared'].get(identity, {})}
        root, file = Path(row['root']), Path(row['file'])
        folder = root.name or root.anchor
        if file.parent != Path('.'):
            folder = str(Path(folder) / file.parent)
        reason = identity_reason(row, snapshot, configured, verified=verified, confirmed=confirmed)
        yield {'id': identity, **metadata, 'folder': folder, 'path': str(root / file), 'file': file.name,
               'duration': row.get('duration') or 0, 'identified': reason == 'identified',
               'reason': reason,
               'available': is_available(row, folders[row['root']]),
               'entry': match['entry'] if match else {
                   'source': 'local', 'localId': identity,
                   'mediaUrl': f'/local-audio/{identity}', 'href': '/library/local',
                   **metadata, 'thumbnail': artwork_url(identity, row),
               }}


def catalog_review_input(row, *, verified=verified_identification):
    metadata = display_metadata(row)
    return (verified(row)['recording_id'], tuple(row['revision']),
            metadata['title'], metadata['artist'], row.get('duration'))


def build_identity_review(music, identity, *, configured, verified=verified_identification,
                          confirmed=confirmed_source):
    snapshot = music.snapshot
    row = snapshot.get('files', {}).get(identity)
    if row is None or row['root'] not in snapshot.get('folders', {}):
        return None
    evidence = row.get('identity_evidence', {})
    patterns = local_filename_formats.enabled(local_filename_formats.load(music.store.settings))
    file = {**display_metadata(row), 'duration': row.get('duration'),
            'tagged': local_filename_formats.tagged(row), 'original_tags': row.get('original_tags', {}),
            'title_source': 'File tags' if local_filename_formats.tagged(row) else 'File name'}
    if evidence.get('candidates'):
        known = music.store.tracks.recording_review_metadata(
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
    match = verified(row)
    source_match = confirmed(row)
    # Catalog versions help the listener compare recordings. The
    # metadata query never changes its identity or authorizes source reuse.
    catalog_pending = False
    if match:
        inputs, catalog_candidates = music._catalog_reviews.get(identity, (None, []))
        if inputs != catalog_review_input(row, verified=verified):
            catalog_candidates = []
            catalog_pending = True
    else:
        catalog_candidates = [] if source_match else music.store.tracks.local_catalog_review_candidates(
            [(file['title'], file['artist']),
             *((candidate.get('title'), candidate.get('artist'))
               for candidate in evidence.get('candidates', ()))], row.get('duration'))
    reason = identity_reason(row, snapshot, configured, verified=verified, confirmed=confirmed)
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
            'file_playback': music.catalog['tracks'].get(identity, {}).get('entry'),
            'catalog_candidates': catalog_candidates, 'catalog_pending': catalog_pending,
            'match': match, 'source_match': source_match, 'rejected': row.get('rejected_recordings', ()),
            'can_undo': 'identity_review' in row, 'can_retry': bool(retry),
            'token': row.get('review_token', str(row['revision'][-1]))}


def apply_identity_review(music, identity, token, action, reference):
    review = music.identity_review(identity)
    if review is None or review['token'] != token:
        return False
    patterns = local_filename_formats.enabled(local_filename_formats.load(music.store.settings))
    with music.lock:
        if music.progress:
            return False
        snapshot = music._published[0]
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
    music._publish(next_snapshot)
    music._schedule_retry()
    return True


def build_file_metadata(snapshot, identity):
    row = snapshot.get('files', {}).get(identity)
    if row is not None and row['root'] in snapshot.get('folders', {}):
        original = original_metadata(row)
        return {**original, **row.get('metadata', {}),
                **{f'orig_{field}': value for field, value in original.items()}}
    return None


def apply_file_metadata(music, identity, metadata):
    snapshot = music.snapshot
    row = snapshot.get('files', {}).get(identity)
    if row is None or row['root'] not in snapshot.get('folders', {}):
        return False
    # Identification can publish between reading the form's file and saving
    # it. Compare against the actual input snapshot, then reapply just the
    # submitted fields once if the writer kept newer facts for the same file.
    for _ in range(2):
        original = original_metadata(row)
        values = {field: value for field, value in {**row.get('metadata', {}), **metadata}.items()
                  if value != original[field]}
        updated = {**row, 'metadata': values}
        if updated == row:
            return True
        next_snapshot = {**snapshot, 'files': {**snapshot['files'], identity: updated}}
        music._publish(next_snapshot, previous_files=snapshot)
        with music.lock:
            snapshot = music._published[0]
        saved = snapshot.get('files', {}).get(identity)
        if (saved is None or saved['root'] not in snapshot.get('folders', {})
                or any(saved[key] != row[key] for key in ('root', 'file', 'revision'))):
            return False
        current = display_metadata(saved)
        if all(current[field] == value for field, value in metadata.items()):
            break
        row = saved
    else:
        return False
    # After association, recording selections also serve the YouTube
    # copy. A local edit must use the same metadata owner as Track Info.
    recording = music.store.tracks.recording_for_source(identity)
    music.store.tracks.update_recording_metadata(recording, metadata)
    music._schedule_retry()
    return True


def find_catalog_candidates(music, identity, row, epoch, *, verified=verified_identification):
    # Identification has already published a usable local recording.
    # This broader search lists versions for review. Exact metadata copies
    # have already been associated by the catalog publication path.
    inputs = catalog_review_input(row, verified=verified)
    candidates = music.store.tracks.local_catalog_review_candidates(
        [(inputs[2], inputs[3])], inputs[4], identified=True)
    with music.lock:
        snapshot = music._published[0]
        current = snapshot.get('files', {}).get(identity)
        if (not music.progress and epoch == music._identity_epoch and current
                and current['root'] in snapshot['folders'] and verified(current)
                and catalog_review_input(current, verified=verified) == inputs):
            music._catalog_reviews[identity] = inputs, candidates
            music.library_revision = uuid4().hex
