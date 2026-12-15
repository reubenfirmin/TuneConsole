"""Retire unused menu descriptors and collect orphaned output files."""
from yt_playlist.core.worker_coordinator import finalize, finalizer
from yt_playlist.repos.recommendation_outputs import CollectionProgress


class GroupEvidence:
    def __init__(self, repository, ledger, admission, output_collector, output_guard):
        self.repository, self.ledger, self.admission = repository, ledger, admission
        self.output_collector, self.output_guard = output_collector, output_guard
        self._orphan_after = ''

    @finalizer
    def retire(self, identities):
        return self.repository.retire(identities)

    @finalizer
    def collect_mix_dictionary(self):
        return self.repository.collect_mix_dictionary()

    def collect_unpublished_mixes(self, limit=128):
        with self.admission():
            identities = self.repository.mix_menu_ids(self._orphan_after, limit)
            ledger = self.ledger()
            missing = [identity for identity in identities if not ledger.contains('opportunity', identity)]
            finalize(self.repository.remove_unpublished_mixes, missing, limit)
            self._orphan_after = identities[-1] if len(identities) == limit else ''
            return len(missing)

    def collect_output_files(self, collector):
        with collector.candidates() as names:
            if names is None:
                return CollectionProgress(pending=True, blocked=True)
            with self.output_guard():
                owned = self.repository.protected_output_files(names, collector.owners)
                progress = collector.remove_unowned(owned)
        if collector.owners and progress.removed_ids:
            finalize(self.repository.delete_unowned_output_receipts, progress.removed_ids)
        return progress

