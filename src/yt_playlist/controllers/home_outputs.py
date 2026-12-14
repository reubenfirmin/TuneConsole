"""Home display validation and file publication."""
from collections import OrderedDict
from dataclasses import dataclass
import os
import threading

from yt_playlist.core.worker_coordinator import finalize, finalizer
from yt_playlist.repos import home_outputs

_READ_CACHE_LOCK = threading.Lock()
_READ_CACHE = OrderedDict()
_READ_CACHE_MAX = 32


def _parts_stat_key(parts):
    key = []
    for part in parts:
        st = os.stat(part[1])
        key.append((part[0], part[1], st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns))
    return tuple(key)


@dataclass(frozen=True)
class Publication:
    prepared: home_outputs.Prepared
    filenames: tuple
    file_ids: tuple = ()


class HomeOutputs:
    def __init__(self, repository, files, read_manifest):
        self.repository = repository
        self.files = files
        self.read_manifest = read_manifest

    def prepare(self, surface, raw, now):
        prepared = raw if isinstance(raw, home_outputs.Prepared) else home_outputs.prepare(surface, raw, now)
        if prepared.surface != surface or prepared.built_at != now:
            raise ValueError('Prepared Home surface or observation time does not match')
        if self.repository.unchanged(prepared):
            try:
                if self.encoded(surface) == prepared.raw:
                    return Publication(prepared, ())
            except (OSError, ValueError):
                pass  # A matching SQL digest cannot establish file health.
        filenames, file_ids = [], []
        try:
            for position, encoded in enumerate(prepared.parts):
                key = str(position)
                integrity = self.files.describe(encoded)
                identity = finalize(self.repository.reserve_file, surface, key, integrity)
                file_ids.append(identity)
                reference = self.files.publish_reserved(identity, encoded, expected=integrity)
                filenames.append((surface, key, *reference))
        except BaseException:
            self._discard_pending(filenames, file_ids)
            raise
        return Publication(prepared, tuple(filenames), tuple(file_ids))

    def _discard_pending(self, filenames, file_ids):
        if hasattr(self.files, 'delete_file'):
            for entry in filenames:
                self.files.delete_file(entry[2])
        if file_ids and hasattr(self.repository, 'discard_pending_files'):
            try:
                finalize(self.repository.discard_pending_files, file_ids)
            except Exception:
                pass

    @finalizer
    def publish(self, publication, *, input_revision=None):
        return self.repository.publish(publication.prepared, publication.filenames,
                                       input_revision=input_revision, file_ids=publication.file_ids)

    def put(self, surface, raw, now, *, input_revision=None):
        with self.files.retained():
            publication = self.prepare(surface, raw, now)
            if publication.file_ids:
                return self.publish(publication, input_revision=input_revision)

    def document(self, surface):
        return self.repository.document(surface)

    def publication_id(self, surface):
        return self.repository.publication_id(surface)

    def encoded(self, surface):
        with self.files.retained():
            manifest = self.document(surface)
            if manifest is None:
                return None
            cache_key = None
            try:
                cache_key = (surface, manifest.digest, manifest.size, _parts_stat_key(manifest.parts))
            except OSError:
                cache_key = None
            if cache_key is not None:
                with _READ_CACHE_LOCK:
                    cached = _READ_CACHE.get(cache_key)
                    if cached is not None:
                        _READ_CACHE.move_to_end(cache_key)
                        return cached
            raw = self.read_manifest(surface, manifest.digest, manifest.size, manifest.parts)
            if raw is not None and cache_key is not None:
                with _READ_CACHE_LOCK:
                    _READ_CACHE[cache_key] = raw
                    _READ_CACHE.move_to_end(cache_key)
                    while len(_READ_CACHE) > _READ_CACHE_MAX:
                        _READ_CACHE.popitem(last=False)
            return raw

    def present(self, surface):
        return self.repository.present(surface)

    def published_after(self, surface, started_at):
        return self.repository.published_after(surface, started_at)

    @finalizer
    def input_revision(self, dependencies):
        return self.repository.input_revision(dependencies)
