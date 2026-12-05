"""Bounded SQL inputs for recommendation bundle preparation."""
from . import recommendation_pool_membership
from threading import RLock

class BundleInputs:
    """SQL adapter also usable by offline importers with a private connection."""
    def __init__(self, conn, lock=None):
        self.conn = conn
        self._lock = RLock() if lock is None else lock

    def recording_ids(self, keys):
        with self._lock:
            result = {}
            for start in range(0, len(keys), 500):
                batch = keys[start:start + 500]
                marks = ','.join('?' for _ in batch)
                result.update(self.conn.execute(f'SELECT identity_key,id FROM recordings WHERE identity_key IN ({marks})', batch))
            return result

    def recent_pools(self, *, generations, limit):
        with self._lock:
            previous = {}
            for row in self.conn.execute(
                    'SELECT m.surface,m.mode_key,m.purpose,p.id,p.pool_key,'
                    'p.input_fingerprint,p.purpose,p.eligible_count,p.content_digest '
                    "FROM (SELECT id FROM recommendation_generations WHERE status!='retiring' ORDER BY id DESC LIMIT ?) g "
                    'JOIN recommendation_surface_pools m ON m.generation_id=g.id '
                    'JOIN recommendation_pools p ON p.id=m.pool_id WHERE p.complete=1 '
                    'AND p.retiring=0 '
                    'ORDER BY g.id DESC LIMIT ?', (generations, limit)):
                previous.setdefault(tuple(row[:3]), []).append(tuple(row[3:]))
            return previous

    def pool_matches(self, identity, prepared):
        with self._lock:
            return recommendation_pool_membership.matches(self.conn, identity, prepared)
