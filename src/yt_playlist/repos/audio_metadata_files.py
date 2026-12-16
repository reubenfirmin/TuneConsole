"""Read detached metadata-source references for audio inference."""
from contextlib import contextmanager

from yt_playlist.core.native_metadata_policy import hydrate_source_values, parse_source_key
from yt_playlist.repos import metadata_runtime_files
from yt_playlist.core.file_collection import retained_reader


class AudioMetadataFiles:
    def __init__(self, runtime_root):
        self.runtime_root = runtime_root

    @contextmanager
    def retained(self):
        with retained_reader(self.runtime_root):
            yield

    def source_values(self, reference, *, max_bytes=256 * 1024):
        if reference['revision'] is None:
            return {}
        observations = metadata_runtime_files.read_at(
            self.runtime_root, 'native', (reference['key'],),
            reference['revision'], max_bytes=max_bytes,
            **({'reference': reference['file']} if reference.get('file') else {}))['observations']
        scope, entity_id = parse_source_key(reference['key'])
        return hydrate_source_values(observations, scope, entity_id)
