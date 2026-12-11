"""Musical-profile file access, conflict policy and ordered publication."""
import hashlib
import json
import time

from yt_playlist.core import file_collection
from yt_playlist.core.activity import WorkBudgetExceeded, check_cancellable_work
from yt_playlist.core.worker_coordinator import finalizer


class MusicalProfiles:
    def __init__(self, repository, files, metadata, predictions, refresh):
        self.repository, self.files, self.metadata = repository, files, metadata
        self.predictions, self.refresh = predictions, refresh
        self.pending_collection = False

    def _write(self, kind, values):
        if not values:
            return []
        records = self.files.describe(kind, values)
        identities = self.repository.reserve_files(records)
        return self.files.write_reserved([record | {'file_id': identity}
            for record, identity in zip(records, identities, strict=True)])

    def collect(self, now, *, limit=None, slice_limit=256, max_seconds=1.0):
        cutoff = now - file_collection.ORPHAN_GRACE_SECONDS
        removed = 0
        if limit is not None:
            removed_ids = []
            with self.files.garbage(cutoff, limit=limit) as candidates:
                for kind, reference, path, info in candidates:
                    if not self.repository.file_required(kind, reference):
                        if self.files.remove(path, info):
                            removed += 1
                            if type(reference) is int:
                                removed_ids.append(reference)
            if removed_ids:
                self.repository.delete_unreferenced_receipts(removed_ids)
            return removed
        deadline = time.monotonic() + max_seconds
        self.pending_collection = False
        while True:
            state = {'more': False, 'blocked': False}
            removed_ids = []
            try:
                with self.files.garbage(cutoff, limit=slice_limit, state=state) as candidates:
                    for kind, reference, path, info in candidates:
                        check_cancellable_work()
                        if not self.repository.file_required(kind, reference):
                            if self.files.remove(path, info):
                                removed += 1
                                if type(reference) is int:
                                    removed_ids.append(reference)
            except WorkBudgetExceeded:
                if removed_ids:
                    self.repository.delete_unreferenced_receipts(removed_ids)
                self.pending_collection = True
                return removed
            if removed_ids:
                self.repository.delete_unreferenced_receipts(removed_ids)
            if state['blocked']:
                self.pending_collection = True
                return removed
            if not state['more']:
                self.pending_collection = False
                return removed
            if time.monotonic() >= deadline:
                self.pending_collection = True
                return removed

    def stale(self, version, limit=32):
        return self.repository.stale(version, limit)

    @finalizer
    def queue_stale(self, version, limit=32):
        return self.repository.queue_stale(version, limit)

    def pending(self):
        return self.repository.pending()

    @finalizer
    def rotate(self, key):
        return self.repository.rotate(key)

    def source_dependencies(self, key):
        return self.repository.source_dependencies(key)

    def source_input(self, key, limit=32, max_bytes=256 * 1024, *, observation_ids=None):
        with self.metadata.retained():
            facts = self.repository.source_facts(key, limit, max_bytes, observation_ids=observation_ids)
            if facts is None:
                return None
            source, pending, ids = facts
            source = dict(source)
            reference = source.pop('reference')
            source['observations'] = self.metadata.source_values(reference, max_bytes=max_bytes)
            return source, pending, ids

    def publish_source(self, key, pending, ids, payload, version, digest, now, limit=32):
        self.repository.assert_idle()
        with self.files.retained():
            owners = self.repository.publication_owners('source', [key])
            reference, = self._write('source', [(key, owners[key], payload, version, digest)])
            return self.repository.publish_source(key, pending, ids, now, limit, reference=reference)

    def recording_inputs(self, keys, max_bytes=8 * 1024 * 1024, *, source_scopes=None):
        keys = list(keys)
        if len(keys) > 512:
            raise ValueError('Musical profile page exceeds 512 identities')
        with self.files.retained():
            facts = self.repository.recording_facts(keys, source_scopes=source_scopes,
                                                    max_sources=64, max_link_scan=4096)
            profiles = self.files.read_page('source', [ref for refs, _choices, _cut in facts.values() for ref in refs],
                                           max_bytes=max_bytes)
            return _recording_inputs(facts, profiles)

    def library_recording_inputs(self):
        """Decode each distinct source once for the full grooming pass."""
        with self.files.retained():
            facts = self.repository.library_recording_facts()
            references = {ref[0]: ref for refs, _choices, _cut in facts.values() for ref in refs}
            profiles = {}
            for page in self.files.read_ordered_pages('source', references.values()):
                check_cancellable_work()
                profiles.update(page)
            return _recording_inputs(facts, profiles)

    def publish_recordings(self, rows, now):
        """Persist musical evidence; current Vibe scores belong to the SQL rows.

        Preparation attaches fits temporarily for content encoding. Never save
        that projection: profile and score publication commit independently.
        """
        self.repository.assert_idle()
        prepared = []
        for key, payload, version, digest in rows:
            if payload is not None:
                profile = json.loads(payload)
                if 'vibes' in profile:
                    profile.pop('vibes')
                    payload = json.dumps(profile, sort_keys=True, separators=(',', ':'), allow_nan=False)
                    digest = hashlib.sha256(payload.encode()).hexdigest()
            prepared.append((key, payload, version, digest))
        with self.files.retained():
            owners = self.repository.publication_owners('recording',
                [key for key, payload, _version, _digest in prepared if payload is not None])
            references = self._write('recording',
                [(key, owners[key], payload, version, digest) for key, payload, version, digest in prepared
                 if payload is not None])
            changed = self.repository.publish_recordings(prepared, now, references=references)
        if changed:
            self.refresh.publish_notification()

    def readiness_fingerprint(self, keys):
        return self.readiness_state(keys)[0]

    def readiness_state(self, keys):
        digest, profiles = hashlib.sha256(), {}
        keys = sorted(set(keys))
        if not keys:
            return digest.hexdigest(), profiles

        # Retain the fingerprint of installed publications by preserving the
        # original 512-key groups in the digest after a single set of reads.
        group_size = 512
        groups = [[] for _ in range(0, len(keys), group_size)]
        group_by_key = {key: index // group_size for index, key in enumerate(keys)}
        rows = self.repository.readiness_rows(keys)
        for row in rows:
            key, policy, _digest, vibe, score, support, source = row
            groups[group_by_key[key]].append(row)
            profile = profiles.setdefault(key, {'version': policy, 'vibes': {'fits': {}}})
            if vibe is not None and policy is not None:
                profile['vibes']['fits'][vibe] = {
                    'score': score, 'support': support, 'source': source}
        for group in groups:
            digest.update(json.dumps(group, separators=(',', ':')).encode())
        return digest.hexdigest(), profiles

    def by_keys(self, keys):
        keys = list(dict.fromkeys(keys))
        with self.files.retained():
            references = []
            for start in range(0, len(keys), 512):
                references.extend(self.repository.profile_references(keys[start:start+512]))
            result = {}
            # Preserve file order across SQL pages, avoiding repeated decoding
            # of the same packed file when a caller reads a complete corpus.
            for page in self.files.read_ordered_pages('recording', references):
                result.update(page)
        selected = list(result)
        for start in range(0, len(selected), 512):
            page = {key: result[key] for key in selected[start:start+512]}
            result.update(self.predictions.overlay(page))
        return result

    def base_profile_pages(self, keys):
        """Read immutable musical evidence before deriving Vibes from SQL rows."""
        keys = list(dict.fromkeys(keys))
        with self.files.retained():
            references = self.repository.profile_references(keys)
            yield from self.files.read_ordered_pages('recording', references)

    def provenance_sources(self, key, digests, *, limit=16, max_bytes=256 * 1024):
        if not digests:
            return [], False
        digests = list(dict.fromkeys(digests))[:64]
        with self.files.retained():
            rows = self.repository.provenance_references(key, digests, limit=limit)
            admitted, used = [], 0
            for row in rows:
                size = len(row[1].encode()) if row[1] else row[6]
                if len(admitted) == limit or used + size > max_bytes:
                    break
                admitted.append(row)
                used += size
            profiles = self.files.read_page('source', admitted, max_bytes=max_bytes)
            return [profiles[row[0]] for row in admitted], set(digests) != {row[3] for row in admitted}


def _recording_inputs(facts, profiles):
    result = {}
    for key, (references, choices, truncated) in facts.items():
        # Conflicting explicit choices block inherited fallback.
        overrides = {field: json.loads(next(iter(values))) if len(values) == 1 else None
                     for field, values in choices.items()}
        result[key] = ([profiles[ref[0]] for ref in references], overrides, truncated)
    return result
