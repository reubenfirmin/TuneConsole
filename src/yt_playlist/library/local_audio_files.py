"""Guarded reads of local audio, embedded metadata, artwork and decoded audio hashes."""
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

from yt_playlist.providers import musicbrainz


logger = logging.getLogger(__name__)
RECORDING_TAGS = frozenset({
    'musicbrainz_trackid', 'musicbrainz_recordingid', 'musicbrainz track id', 'ufid:http://musicbrainz.org',
})
# Force an audio demuxer so a renamed playlist cannot open other files.
AUDIO_FORMATS = {
    '.aac': ('audio/aac', 'aac'), '.flac': ('audio/flac', 'flac'),
    '.m4a': ('audio/mp4', 'mov'), '.m4b': ('audio/mp4', 'mov'),
    '.mp3': ('audio/mpeg', 'mp3'),
    '.oga': ('audio/ogg', 'ogg'), '.ogg': ('audio/ogg', 'ogg'),
    '.opus': ('audio/ogg', 'ogg'), '.wav': ('audio/wav', 'wav'),
    '.weba': ('audio/webm', 'matroska'), '.webm': ('audio/webm', 'matroska'),
}
LOOKUP_RETRY_SECONDS = 60


def file_revision(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def open_registered_audio(root, row):
    """Open the registered revision without following a replaced path component."""
    path = root / row['file']
    if row.get('probe_pending') or not path.is_relative_to(root) or '..' in path.parts:
        raise FileNotFoundError(path)
    directory_mode = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, directory_mode)
    try:
        for component in path.parts[1:-1]:
            next_fd = os.open(component, directory_mode, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        audio = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    finally:
        os.close(fd)
    file = os.fdopen(audio, 'rb')
    info = os.fstat(file.fileno())
    if not stat.S_ISREG(info.st_mode) or file_revision(info) != row['revision']:
        file.close()
        raise FileNotFoundError(path)
    return file


def audio_tool(name):
    if sys.platform == 'darwin' and getattr(sys, 'frozen', False):
        bundled = Path(sys._MEIPASS) / 'audio-tools' / name
        return str(bundled) if os.access(bundled, os.X_OK) else None
    return shutil.which(name)


def recording_tag(tags):
    values = {musicbrainz.recording_id_from_reference(tags[key]) for key in RECORDING_TAGS if tags.get(key)}
    return next(iter(values)) if len(values) == 1 else None


def _id3_size(data):
    # ID3v2 tag sizes and v2.4 frame sizes use seven bits per byte.
    if any(byte >= 128 for byte in data):
        return 0
    size = 0
    for byte in data:
        size = (size << 7) | byte
    return size


def id3_recording_tag(file):
    """Read Picard's MusicBrainz UFID frame, which ffprobe omits."""
    file.seek(0)
    header = file.read(10)
    if (len(header) != 10 or header[:3] != b'ID3' or header[3] not in (3, 4)
            or header[5] & 0xc0):
        return None
    end = 10 + min(_id3_size(header[6:]), 16 * 1024 * 1024)
    owner = b'http://musicbrainz.org\x00'
    while file.tell() + 10 <= end:
        frame = file.read(10)
        if len(frame) != 10 or frame[0] == 0:
            break
        size = _id3_size(frame[4:8]) if header[3] == 4 else int.from_bytes(frame[4:8], 'big')
        if size <= 0 or file.tell() + size > end:
            break
        if frame[:4] == b'UFID' and frame[9] == 0 and size == len(owner) + 36:
            payload = file.read(size)
            if payload.startswith(owner):
                return payload[len(owner):].decode('ascii', errors='replace')
        else:
            file.seek(size, 1)
    return None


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
            ufid = id3_recording_tag(audio) if demuxer == 'mp3' else None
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
                'recording_tag': recording_tag(tags),
                'artwork_stream': artwork,
                'audio_layout': [streams[0].get(key) for key in ('sample_rate', 'channels', 'channel_layout')],
                'duration': round(duration) if math.isfinite(duration) and duration > 0 else 0}
    except (ValueError, subprocess.SubprocessError):
        logger.debug('Could not read local audio metadata for %s', path, exc_info=True)
        return None


def read_artwork(root, row):
    stream = row.get('artwork_stream')
    decoder = audio_tool('ffmpeg')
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
