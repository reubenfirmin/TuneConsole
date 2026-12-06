"""Measure what tag and fingerprint evidence can identify in a local folder."""

import argparse
from base64 import b64encode
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import UUID

from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.integrations.musicbrainz import USER_AGENT
from yt_playlist.providers import musicbrainz
from yt_playlist.library.local_music import AUDIO_FORMATS


ACOUSTID_LOOKUP = 'https://api.acoustid.org/v2/lookup'


@dataclass(frozen=True)
class AudioEvidence:
    duration: float
    fingerprint: str


def audio_files(root: Path):
    """Yield audio candidates recursively without descending into symlinked folders."""
    for directory, _, names in os.walk(root, followlinks=False):
        for name in sorted(names):
            path = Path(directory) / name
            if path.suffix.lower() in AUDIO_FORMATS and not path.is_symlink() and path.is_file():
                yield path


def fingerprint(path: Path) -> AudioEvidence:
    """Use the installed FFmpeg Chromaprint muxer and ignore file tags."""
    ffprobe = ['ffprobe', '-v', 'error', '-protocol_whitelist', 'file',
               '-show_entries', 'format=duration', '-of', 'default=nw=1:nk=1']
    duration = float(subprocess.check_output([*ffprobe, str(path)], timeout=15, text=True))
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError('Audio duration is unavailable')
    ffmpeg = ['ffmpeg', '-v', 'error', '-nostdin', '-protocol_whitelist', 'file', '-i', str(path),
              '-map', '0:a:0', '-t', '120', '-f', 'chromaprint', 'pipe:1']
    encoded = subprocess.check_output(ffmpeg, timeout=30, text=True).strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]+', encoded):
        raise ValueError('Audio fingerprint is unavailable')
    return AudioEvidence(duration, encoded)


def acoustid_lookup(evidence: AudioEvidence, client_key: str):
    body = urlencode({
        'client': client_key,
        'duration': round(evidence.duration),
        'fingerprint': evidence.fingerprint,
        'meta': 'recordingids',
    }).encode('ascii')
    request = Request(ACOUSTID_LOOKUP, data=body, headers={
        'Content-Type': 'application/x-www-form-urlencoded',
        'User-Agent': USER_AGENT,
    })
    with urlopen(request, timeout=12) as response:
        result = json.load(response)
    if result.get('status') != 'ok':
        code = result.get('error', {}).get('code')
        raise ValueError(f'AcoustID lookup failed (code {code})')
    return result.get('results', ())


def recording_candidate(results) -> str | None:
    """Accept one recording among the strong, near-best fingerprint results."""
    best = max((row.get('score', 0) for row in results), default=0)
    if best < 0.95:
        return None
    contenders = [row for row in results if row.get('score', 0) >= best - 0.05]
    if any(not row.get('recordings') for row in contenders):
        return None
    try:
        recordings = {str(UUID(recording['id'])) for row in contenders for recording in row['recordings']}
    except (KeyError, TypeError, ValueError):
        return None
    return next(iter(recordings)) if len(recordings) == 1 else None


def identify(evidence: AudioEvidence, results):
    mbid = recording_candidate(results)
    if not mbid:
        return None
    recording = musicbrainz.recording_details(mbid)
    length = recording.get('length')
    if type(length) is not int or abs(length / 1000 - evidence.duration) > 3:
        return None
    return recording


def tagged_metadata(path, read_tags):
    tag = read_tags(path)
    if tag is None or not (title := (tag.title or '').strip()) or not (artist := (tag.artist or '').strip()):
        return None
    result = {'title': title, 'artist': artist, 'album': (tag.album or '').strip(),
              'duration_seconds': tag.duration or 0}
    image = tag.images.any
    if image and image.mime_type in {'image/jpeg', 'image/png', 'image/webp'} and len(image.data) <= 512_000:
        result['artwork'] = {'type': image.mime_type, 'base64': b64encode(image.data).decode('ascii')}
    return result


def recording_metadata(recording):
    title = (recording.get('title') or '').strip()
    artist = ''.join(
        credit if isinstance(credit, str) else
        (credit.get('name') or (credit.get('artist') or {}).get('name') or '') + (credit.get('joinphrase') or '')
        for credit in recording.get('artist-credit', ())
    ).strip()
    if not title or not artist:
        return None
    metadata = {'title': title, 'artist': artist, 'mb_recording_id': recording['id']}
    releases = {row['id']: row['title'] for row in recording.get('releases', ()) if row.get('id') and row.get('title')}
    if len(releases) == 1:
        reference, album = next(iter(releases.items()))
        metadata.update(album=album, release_reference=reference)
    if work := musicbrainz.work_candidate(recording['id'], recording):
        metadata['composition'] = {'title': work['title'], 'reference': work['work_reference']}
    return metadata


def scan(root, client=None, read_tags=None):
    lookup_cache = {}
    for path in audio_files(root):
        result = {'file': str(path.relative_to(root))}
        if read_tags and (tags := tagged_metadata(path, read_tags)):
            yield {**result, **tags, 'status': 'identified'}
            continue
        try:
            evidence = fingerprint(path)
        except (OSError, subprocess.SubprocessError, ValueError):
            yield {**result, 'status': 'fingerprint_failed'}
            continue
        result['duration_seconds'] = round(evidence.duration, 2)
        if not client:
            yield {**result, 'status': 'fingerprinted'}
            continue
        try:
            if evidence not in lookup_cache:
                matches = acoustid_lookup(evidence, client)
                time.sleep(0.35)
                recording = identify(evidence, matches)
                lookup_cache[evidence] = recording_metadata(recording) if recording else None
        except (IntegrationUnavailable, URLError, TimeoutError, ValueError):
            yield {**result, 'status': 'lookup_unavailable'}
            continue
        metadata = lookup_cache[evidence]
        yield {**result, **metadata, 'status': 'identified'} if metadata else {**result, 'status': 'unresolved'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--lookup', action='store_true', help='Look up fingerprints with AcoustID')
    parser.add_argument('--read-tags', action='store_true', help='Use TinyTag metadata before fingerprint lookup')
    parser.add_argument('--output', type=Path, help='Write the JSON lines report to this file')
    args = parser.parse_args()
    try:
        root = args.folder.expanduser().resolve(strict=True)
    except OSError:
        parser.error('folder is unavailable')
    if not root.is_dir():
        parser.error('folder must be a directory')
    client = os.environ.get('ACOUSTID_CLIENT_KEY') if args.lookup else None
    if args.lookup and not client:
        parser.error('set ACOUSTID_CLIENT_KEY for AcoustID lookup')
    read_tags = None
    if args.read_tags:
        try:
            from tinytag import TinyTag, TinyTagException
        except ImportError:
            parser.error("install TinyTag 2.x or run uv with --with 'tinytag>=2,<3'")

        def read_tags(path):
            try:
                return TinyTag.get(path, image=True)
            except (OSError, TinyTagException):
                return None

    rows = list(scan(root, client, read_tags))
    report = ''.join(json.dumps(row) + '\n' for row in rows)
    if args.output:
        args.output.write_text(report)
    else:
        print(report, end='')


if __name__ == '__main__':
    main()
