"""Audio formats and guarded reads of registered local files."""
import os
from pathlib import Path
import stat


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
