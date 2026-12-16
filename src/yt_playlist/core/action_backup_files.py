"""Exact playlist backup bytes retained by action history."""
import hashlib
from uuid import uuid4

from yt_playlist.core import fao
from .file_paths import action_backup_record_path as record_path

MAX_BYTES = 64 * 1024 * 1024


def verified(filename,digest=None,size=None,*,with_age=False):
    limit = MAX_BYTES if size is None else min(size, MAX_BYTES)
    try:
        with fao.read(filename, max_bytes=limit, digest=digest) as stream:
            encoded = stream.read(limit + 1)
            age = stream.info
            actual = stream.digest.hexdigest() if stream.digest is not None else hashlib.sha256(encoded).hexdigest()
    except (fao.CorruptFile, fao.FileBudgetExceeded) as exc:
        raise ValueError('Action backup bytes do not match their committed reference') from exc
    if not encoded or len(encoded) > MAX_BYTES or (size is not None and len(encoded) != size):
        raise ValueError('Action backup bytes do not match their committed reference')
    result = encoded, actual, len(encoded)
    return (result, age) if with_age else result


class ActionBackupFiles:
    def __init__(self, root):
        self.root = root

    def reference(self, filename, *, historical=False):
        if filename is None:
            return (None, None, None, 'none'), None
        if not isinstance(filename, str) or not filename:
            raise ValueError('Action backup requires a filename')
        try:
            encoded, digest, size = verified(filename)
        except FileNotFoundError:
            if historical:
                return (filename, None, None, 'missing_historical'), None
            raise ValueError('Action backup is missing; remote mutation was not admitted') from None
        import json
        value = json.loads(encoded)
        if not isinstance(value, dict):
            raise ValueError('Unsupported playlist recovery backup')
        version = value.get('snapshot_version', 1)
        if version == 3:
            saved = value.get('local_playlist')
            valid = (type(value.get('playlist_id')) is int and value['playlist_id'] > 0
                     and isinstance(saved, dict) and isinstance(saved.get('entries'), list))
        else:
            valid = (version in (1, 2) and isinstance(value.get('tracks'), list)
                     and bool(value.get('ytm_playlist_id')))
        if not valid:
            raise ValueError('Unsupported playlist recovery backup')
        return (filename, digest, size, 'verified'), value

    def retain(self, filename, *, expected):
        (encoded, digest, size), age = verified(filename, with_age=True)
        if (digest, size) != expected:
            raise ValueError('Action backup changed before publication')
        path = record_path(self.root, uuid4().hex)
        # The controller retains the domain root through the final SQL update.
        fao.write(path, fao.Content(encoded, metadata=age, max_bytes=MAX_BYTES))
        return str(path)
