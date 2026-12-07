"""Opaque recommendation output access, independent of SQLite owners."""
from pathlib import Path
import hashlib

from . import fao, recommendation_content
from .file_collection import retained_reader


class RecommendationFiles:
    def __init__(self, root=None):
        self.root = root

    def retained(self):
        return retained_reader(self.root)

    def describe(self, encoded):
        return recommendation_content.describe(encoded)

    def publish_reserved(self, identity, encoded, *, expected, age=None):
        if (not isinstance(encoded, bytes) or not 0 < len(encoded) <= recommendation_content.MAX_BYTES
                or len(encoded) != expected[1]):
            raise ValueError('Recommendation output changed after reservation')
        path = recommendation_content.record_path(self.root, identity)
        try:
            fao.write(path, fao.Content(encoded, max_bytes=recommendation_content.MAX_BYTES,
                                        metadata=age, digest=expected[0]))
        except fao.CorruptFile as exc:
            raise ValueError('Recommendation output changed after reservation') from exc
        return str(path), *expected

    def exists(self, filename):
        return Path(filename).is_file()

    def delete_file(self, filename):
        path = Path(filename)
        return bool(fao.delete(path, missing_ok=True)) or not path.exists()

    def read(self, reference, *, surface, chunk_key):
        return recommendation_content.read(reference['filename'], reference['content_digest'],
            reference['byte_size'], surface=surface, chunk_key=chunk_key)

    def display(self, chunks, ranks, surface):
        wanted, result = set(ranks), {}
        for row in chunks:
            value = self.read(row, surface=surface, chunk_key=row['chunk_key'])
            for rank, owner, explanation in value['rows']:
                if rank in wanted:
                    result[rank] = {**explanation, 'owner': owner}
        return result
