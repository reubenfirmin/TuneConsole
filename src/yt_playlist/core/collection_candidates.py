"""Database-free inventory, reader admission and collection-file deletion."""
from itertools import islice
from pathlib import Path
import time

from . import fao, file_collection
from .activity import check_cancellable_work
from .collection_files import record_id
from .file_paths import action_backup_record_id as backup_record_id


class CollectionCandidates:
    def __init__(self, root):
        self.root = Path(root)
        self.paths = file_collection.walk_entries(root, max_depth=2)
        self.batch = None
        self.complete = False
        self.removed = 0
        self.removed_ids = []

    def prepare(self, limit):
        if self.batch is not None or self.complete:
            return False
        entries = list(islice(self.paths, limit))
        self.complete = len(entries) < limit
        self.batch = [path for path in entries if path is not None
                      and (record_id(path) is not None or backup_record_id(path) is not None)]
        return True

    def collecting(self):
        return file_collection.collector(self.root)

    def remove(self, owned, *, now=None):
        removed = 0
        cutoff = (time.time() if now is None else now) - file_collection.ORPHAN_GRACE_SECONDS
        for path in self.batch:
            check_cancellable_work()
            if str(path) in owned:
                continue
            identity = record_id(path)
            info = file_collection.read_aged_info(path, cutoff)
            if info is None:
                continue
            try:
                deleted = fao.delete(path, expected=info.identity, missing_ok=True)
            except fao.FileChanged:
                continue
            removed += deleted
            self.removed += deleted
            if deleted and identity is not None:
                # A resumed scan cannot rediscover a file that is already gone.
                self.removed_ids.append(identity)
        return removed

    def close(self):
        self.paths.close()
        self.batch = None
        self.complete = True
