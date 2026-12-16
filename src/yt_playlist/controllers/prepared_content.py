"""Content preparation over catalog facts and discovery inputs."""
import hashlib
import json

from yt_playlist.core.worker_coordinator import finalize
from yt_playlist.repos import prepared_inputs


def _capture_prepared_inputs(pending, facts, discovered):
    result = []
    for key, revision in pending:
        genre, year = facts['content'].get(key, (None, None))
        year = year[:4] if year and year[:4].isdigit() else None
        discovery = discovered.get(key)
        payload = {
            'library': ({'genre': genre, 'year': year, 'audio': facts['audio'].get(key, {})}
                        if key in facts['library'] else None),
            'discovered': ({'genre': discovery.get('genre'), 'year': discovery.get('year'),
                            'audio': discovery.get('audio', {})} if discovery else None),
        }
        raw = json.dumps(payload, sort_keys=True, separators=(',', ':'))
        digest = hashlib.sha256(raw.encode()).hexdigest()
        result.append((key, revision, raw, digest, facts['previous'].get(key) != digest))
    return result


class PreparedContent:
    def __init__(self, repository, discovery, refresh):
        self.repository = repository
        self.discovery = discovery
        self.refresh = refresh

    def capture(self, pending, *, mask_numeric=False):
        return self.capture_with_previous(pending, mask_numeric=mask_numeric)[0]

    def capture_with_previous(self, pending, *, mask_numeric=False):
        pending = list(pending)
        keys = [key for key, _revision in pending]
        if not keys:
            return [], {}
        with self.repository.capture_reads(keys):
            facts = self.repository.capture_facts(keys, mask_numeric=mask_numeric)
            discovered = self.discovery.discovered_tracks_by_keys(keys, metadata_only=mask_numeric)
        return _capture_prepared_inputs(pending, facts, discovered), facts['previous']

    def pending(self, limit=32):
        return self.repository.pending(limit)

    def requeue_recording(self, recording_id):
        return self.repository.requeue_recording(recording_id)

    def has_pending(self):
        return self.repository.has_pending()

    def recording_owners(self, keys):
        return self.repository.recording_owners(keys)

    def progress(self):
        return self.repository.progress()

    def changed_since(self, revision):
        return self.repository.changed_since(revision)

    def publish_capture(self, rows, now):
        rows = list(rows)
        values = []
        for key, _revision, raw, digest, different in rows:
            if different:
                payload = json.loads(raw)
                values.append((key, prepared_inputs.flatten(payload), digest, not any(payload.values())))
        # Notify before accepting a new digest. A retry after a later failure
        # may find that digest already installed. Acknowledge the batch last.
        if values:
            self.refresh.enqueue()
        changed = self.repository.publish_capture(values, now)
        self.repository.acknowledge([(key, revision) for key, revision, *_ in rows])
        return changed

    def rotate(self, pending):
        return finalize(self.repository.rotate, pending)

    def corpus(self, limit, *, max_bytes=None):
        return self.repository.corpus(limit, max_bytes=max_bytes)

    def missing_previous_inputs(self):
        return self.repository.missing_previous_inputs()

    def missing_unqueued(self, limit=32, *, after=None):
        return self.repository.missing_unqueued(limit, after=after)

    def enqueue_missing(self, keys):
        return self.repository.enqueue_missing(keys)

    def vector_storage_bytes(self):
        return self.repository.vector_storage_bytes()

    def serial(self):
        return self.repository.serial()
