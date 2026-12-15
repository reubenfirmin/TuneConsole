"""Musical-profile file access, conflict policy and ordered publication."""
import hashlib
from itertools import batched
import json
import time

from yt_playlist.core import file_collection
from yt_playlist.core.activity import WorkBudgetExceeded, check_cancellable_work
from yt_playlist.core.worker_coordinator import finalize, finalizer


class MusicalProfiles:
    def __init__(self, repository, files, metadata, predictions, refresh, *, file_repository=None):
        self.repository, self.files, self.metadata = repository, files, metadata
        self.predictions, self.refresh = predictions, refresh
        self.file_repository = file_repository if file_repository is not None else repository
        self.pending_collection = False
        self._staged_recordings = None

    def _write(self, kind, values):
        if not values:
            return []
        records = self.files.describe(kind, values)
        identities = finalize(self.file_repository.reserve_files, records)
        return self.files.write_reserved([record | {'file_id': identity}
            for record, identity in zip(records, identities, strict=True)])

    def coalesce_sparse_packs(self, *, min_rows=8, min_packs=8, max_rows=128):
        """Fold fragmented small profile packs into multi-record packs."""
        if not hasattr(self.repository, 'sparse_pack_heads'):
            return 0
        moved = 0
        for kind in ('recording', 'source'):
            rows, sparse_count = self.repository.sparse_pack_heads(kind, min_rows=min_rows, limit=max_rows)
            if sparse_count < min_packs or len(rows) < 2:
                continue
            cache = {}
            values = [
                (key, owner, self.files._original(kind, (key, owner, pub, size, version, digest), cache),
                 version, digest)
                for key, _raw, version, digest, owner, pub, size in rows
            ]
            references = self._write(kind, values)
            if references:
                moved += finalize(self.repository.commit_coalesced_pack, kind, references)
        return moved

    def collect(self, now, *, limit=None, slice_limit=256, max_seconds=1.0):
        if limit is None:
            self.coalesce_sparse_packs()
        cutoff = now - file_collection.ORPHAN_GRACE_SECONDS
        removed = 0
        if limit is not None:
            removed_ids = []
            with self.files.garbage(cutoff, limit=limit) as candidates:
                for kind, reference, path, info in candidates:
                    if not self.repository.file_required(kind, reference):
                        if self.files.remove(path, info):
                            removed += 1
                            removed_ids.append(reference)
            if removed_ids:
                finalize(self.repository.delete_unreferenced_receipts, removed_ids)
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
                                removed_ids.append(reference)
            except WorkBudgetExceeded:
                if removed_ids:
                    finalize(self.repository.delete_unreferenced_receipts, removed_ids)
                self.pending_collection = True
                return removed
            if removed_ids:
                finalize(self.repository.delete_unreferenced_receipts, removed_ids)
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
            return finalize(self.repository.publish_source, key, pending, ids, now, limit, reference=reference)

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

    @staticmethod
    def _clean_recording_rows(rows):
        prepared = []
        for key, payload, version, digest in rows:
            if payload is not None:
                profile = json.loads(payload)
                if 'vibes' in profile:
                    profile.pop('vibes')
                    payload = json.dumps(profile, sort_keys=True, separators=(',', ':'), allow_nan=False)
                    digest = hashlib.sha256(payload.encode()).hexdigest()
            prepared.append((key, payload, version, digest))
        return tuple(prepared)

    def stage_recordings(self, rows, *, owners=None, target=None):
        """Prepare immutable recording profile packs off the serving writer lock."""
        rows_tuple = tuple(rows)
        prepared = self._clean_recording_rows(rows_tuple)
        present_keys = [key for key, payload, _version, _digest in prepared if payload is not None]
        state = self.repository.recording_publication_state(present_keys)
        to_write = []
        for key, payload, version, digest in prepared:
            if payload is None:
                continue
            rid, cur_version, cur_digest = state[key]
            if owners is not None and key in owners and owners[key] != rid:
                rid = owners[key]
            elif (cur_version, cur_digest) == (version, digest):
                continue
            to_write.append((key, rid, payload, version, digest))
        with self.files.retained():
            references = tuple(self._write('recording', to_write))
        staged = (rows_tuple, prepared, references)
        owner = target if target is not None else self
        owner._staged_recordings = staged
        return staged

    def publish_recordings(self, rows, now):
        """Persist musical evidence; current Vibe scores belong to the SQL rows.

        Preparation attaches fits temporarily for content encoding. Never save
        that projection: profile and score publication commit independently.
        """
        self.repository.assert_idle()
        rows_tuple = tuple(rows)
        staged = self._staged_recordings
        self._staged_recordings = None
        with self.files.retained():
            if staged is not None and staged[0] == rows_tuple:
                _, prepared, staged_refs = staged
                by_key = {ref[0]: ref for ref in staged_refs}
            else:
                prepared = self._clean_recording_rows(rows_tuple)
                by_key = {}
            present_keys = [key for key, payload, _version, _digest in prepared if payload is not None]
            live_state = self.repository.recording_publication_state(present_keys)
            references = []
            missing_writes = []
            for key, payload, version, digest in prepared:
                if payload is None:
                    continue
                rid, cur_version, cur_digest = live_state[key]
                if (cur_version, cur_digest) == (version, digest):
                    continue
                ref = by_key.get(key)
                if ref is not None and ref[1] == rid and ref[4:6] == (version, digest):
                    references.append(ref)
                else:
                    missing_writes.append((key, rid, payload, version, digest))
            if missing_writes:
                references.extend(self._write('recording', missing_writes))
            changed = finalize(self.repository.publish_recordings, prepared, now, references=references)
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
        return {key: profile for page in self.profile_pages(keys) for key, profile in page.items()}

    def profile_pages(self, keys):
        """Group by file first, then batch the score lookups across small files."""
        items = (item for page in self.base_profile_pages(keys) for item in page.items())
        for rows in batched(items, 128):
            yield self.predictions.overlay(dict(rows))

    def base_profile_pages(self, keys):
        """Read immutable musical evidence before deriving Vibes from SQL rows."""
        keys = list(dict.fromkeys(keys))
        with self.files.retained():
            references = []
            for start in range(0, len(keys), 512):
                check_cancellable_work()
                references.extend(self.repository.profile_references(keys[start:start+512]))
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
