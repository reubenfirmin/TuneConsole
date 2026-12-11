"""Prepare and publish diagnostic reports without involving worker scheduling."""
from yt_playlist.core.activity import check_cancellable_work


class ModelHealth:
    def __init__(self, *, snapshot, input_key, calculate, reports, surface,
                 capture_destination=None, destination_valid=None):
        self.snapshot, self.input_key, self.calculate = snapshot, input_key, calculate
        self.reports, self.surface = reports, surface
        self.capture_destination = capture_destination
        self.destination_valid = destination_valid

    def prepare(self, now):
        with self.snapshot() as snapshot:
            stamp = self.input_key(now)
            previous = snapshot.store.rec_proposals.get_proposals(self.surface)
            destination = (self.capture_destination(snapshot.store)
                           if self.capture_destination is not None else None)
            report = self.calculate(snapshot.store, now, stamp)
            check_cancellable_work()
            applied = False
            def commit():
                nonlocal applied
                if self.reports.get_proposals(self.surface) != previous:
                    return
                if self.destination_valid is not None and not self.destination_valid(destination):
                    return
                self.reports.put_proposals(self.surface, report, now)
                applied = True
            return report if snapshot.publish_ordered(commit) and applied else None
