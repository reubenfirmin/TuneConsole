"""Discover folder contents and match changed files to their previous recording identities."""
import os
from pathlib import Path
import stat

from yt_playlist.core.worker_coordinator import checkpoint as worker_checkpoint
from yt_playlist.library import local_audio_files
from yt_playlist.library.local_audio_files import AUDIO_FORMATS, audio_tool, file_revision
from yt_playlist.library.local_catalog import entity_id


UNSUPPORTED_AUDIO = frozenset({'.aif', '.aifc', '.aiff', '.alac', '.ape', '.dsf', '.mka', '.mpc', '.wma', '.wv'})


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


def scan_folder(root, root_identity, snapshot, checkpoint, *, cancelled, report, checked, now):
    """Return a complete proposed snapshot, or None if the scan was cancelled."""
    root_name = str(root)
    summary = {'folder': root_name, 'checked': 0, 'indexed': 0, 'unreadable': 0}
    all_files = snapshot.get('files', {})
    missing = snapshot.get('missing_files', {})
    previous = {identity: row for collection in (missing, all_files) for identity, row in collection.items()
                if row['root'] == root_name}
    prior_paths = {row['file']: identity for identity, row in previous.items() if identity in all_files}
    by_inode = {tuple(row['revision'][:2]): (identity, row)
                for identity, row in previous.items() if row.get('revision')}
    probe = audio_tool('ffprobe')
    decoder = audio_tool('ffmpeg')
    files = {}
    unreadable_files = []
    unsupported_files = []
    pending_probes = set()
    seen = set()
    resumed = ({tuple(row['revision']): row for row in checkpoint['files']}
               if (checkpoint.get('root'), checkpoint.get('identity')) == (root_name, root_identity) else {})
    root_before = root.stat()
    if file_revision(root_before)[:2] != root_identity:
        raise OSError('Music folder changed before the scan')
    for path, info in audio_files(root):
        worker_checkpoint()
        if cancelled():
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
                tags = local_audio_files.read_audio_tags(root, row, probe)
                if tags:
                    row['original_tags'] = tags.get('original_tags', {})
                    row['artwork_stream'] = tags.get('artwork_stream')
                    row.update((key, tags[key]) for key in ('recording_tag', 'audio_layout') if key in tags)
            if not row.get('audio_digest'):
                if cancelled():
                    return
                row['audio_digest'] = local_audio_files.audio_digest(root, row, decoder)
        else:
            row = resumed.get(tuple(revision))
            if row is not None:
                row = {**row, 'file': name}
                if not row['tagged']:
                    row['title'] = path.stem
            else:
                row = {'root': root_name, 'file': name, 'revision': revision}
                tags = local_audio_files.read_audio_tags(root, row, probe)
                if tags is None:
                    existing_id = old_id if old_id in all_files else prior_paths.get(name)
                    if existing_id is not None:
                        pending_probes.add(existing_id)
                    unreadable_files.append(name)
                    summary['unreadable'] += 1
                    report(summary)
                    continue
                row.update(tags, title=tags.get('title') or path.stem,
                           tagged=bool(tags.get('title') or tags.get('artist')))
                row.setdefault('artwork_stream', None)
                if tags:
                    row.setdefault('original_tags', {})
                if cancelled():
                    return
                row['audio_digest'] = local_audio_files.audio_digest(root, row, decoder)
                existing_id = old_id if old_id in all_files else prior_paths.get(name)
                if (row['audio_digest'] is None and existing_id is not None
                        and previous[existing_id].get('audio_digest')):
                    pending_probes.add(existing_id)
                    unreadable_files.append(name)
                    summary['unreadable'] += 1
                    continue
            checked(row)
            if cached and _same_audio(cached, row):
                media_id, row = old_id, {**cached, **row}
            else:
                media_id = entity_id('audio', (root_name, revision))
        seen.add(inode)
        files[media_id] = row
        summary['indexed'] = len(files)
        report(summary)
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
    return {**snapshot, 'folders': folders,
            'files': {**{identity: row for identity, row in all_files.items() if identity not in previous},
                      **retained},
            'missing_files': {**{identity: row for identity, row in missing.items()
                                 if identity not in retained},
                              **{identity: row for identity, row in previous.items()
                                 if identity not in retained and any(row.get(key) for key in
                                     ('identification', 'source_association', 'rejected_recordings',
                                      'metadata'))}},
            'configured_at': snapshot.get('configured_at', now())}
