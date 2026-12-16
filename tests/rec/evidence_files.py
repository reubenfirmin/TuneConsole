"""Stable fake file IDs for filesystem-only publication and retention tests."""
import hashlib

from yt_playlist.core import evidence_ledger, fao
from yt_playlist.core.evidence_paths import record_path


class EvidenceLedger(evidence_ledger.EvidenceLedger):
    def _path(self, kind, identity):
        address = int.from_bytes(hashlib.sha256(str(identity).encode()).digest()[:8], 'big')
        return record_path(self.directory, kind, address)

    def _read_bytes(self, path):
        return fao.read(path).bytes
