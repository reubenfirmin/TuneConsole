"""Coordinate retained contexts, explicit SQL roots and orphan-file collection."""
import time

from yt_playlist.controllers.group_reference_context import resolve
from yt_playlist.core import group_evidence
from yt_playlist.repos import recommendation_references
from yt_playlist.controllers.prepared_references import FIELDS, PREPARED
from yt_playlist.repos.recommendation_outputs import CollectionProgress


class GroupEvidence:
    def __init__(self, repository, ledger, admission, files, output_guard):
        self.repository, self.ledger, self.admission = repository, ledger, admission
        self.files, self.output_guard = files, output_guard
        self._orphan_after = ''

    def replace_prepared(self, surface, data, at):
        prepared = self.prepare_references(surface, data, at)
        if prepared is not None:
            return self.repository.replace_prepared(*prepared)

    def prepare_references(self, surface, data, at):
        if surface not in PREPARED:
            return
        at = time.time() if at is None else at
        data = data if isinstance(data, dict) else {}
        kind = 'prepared'
        generations = recommendation_references.prepared_generations(surface, data)
        operations = []
        for field in FIELDS:
            identity = 'proposal:' + surface + ':' + field
            value = data.get(field) if field == 'context' else None
            references = []
            if value:
                references = recommendation_references.references(resolve(value, self.ledger()))
            operations.append((identity, references))
        return kind, surface, tuple(operations), generations

    def retain(self, kind, identity, value, at, *, strict, recommendations):
        owner = group_evidence.prepare(kind, identity, value, at)
        return self.repository.retain(owner, strict=strict, recommendations=recommendations)

    def release(self, kind, identity):
        return self.repository.release(kind, identity)

    def retire(self, kind, identities):
        return self.repository.retire(kind, identities, mixes=kind == 'offer')

    def collect_mix_dictionary(self):
        return self.repository.collect_mix_dictionary()

    def collect_unpublished_mixes(self, limit=128):
        with self.admission():
            identities = self.repository.mix_menu_ids(self._orphan_after, limit)
            ledger = self.ledger()
            missing = [identity for identity in identities if not ledger.contains('opportunity', identity)]
            self.repository.remove_unpublished_mixes(missing, limit)
            self._orphan_after = identities[-1] if len(identities) == limit else ''
            return len(missing)

    def output_collector(self):
        return self.files.collector()

    def collect_output_files(self, collector):
        with self.output_guard(), collector.candidates() as names:
            if names is None:
                return CollectionProgress(pending=True, blocked=True)
            owned = self.repository.protected_output_files(names, collector.owners)
            progress = collector.remove_unowned(owned)
        if collector.owners and progress.removed_ids:
            self.repository.delete_unowned_output_receipts(progress.removed_ids)
        return progress

    def identities(self, kind, after, limit):
        return self.repository.identities(kind, after, limit)

    def roots_complete(self):
        return self.repository.roots_complete()

