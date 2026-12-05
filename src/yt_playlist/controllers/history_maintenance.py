"""Verified history repair over independent persistence owners."""
import hashlib
import json
import logging
import math

from yt_playlist.core.repair import CORROBORATION_TOLERANCE_DAYS
from yt_playlist.core.worker_coordinator import finalizer

logger = logging.getLogger(__name__)


class HistoryMaintenance:
    def __init__(self, repository, files, guard):
        self.repository, self.files, self.guard = repository, files, guard

    def repair_verified_imports(self):
        with self.guard():
            imports = self.repository.verified_imports()
            if not imports:
                return
            # Hash every verified interval: an older import can be verified later.
            evidence = [tuple(row.values()) for row in imports]
            watermark = hashlib.sha256(json.dumps(evidence).encode()).hexdigest()
            if watermark == self.repository.verified_imports_repaired():
                return
            windows = []
            for row in imports:
                start, end = row['coverage_start'], row['coverage_end']
                if not math.isfinite(start) or not math.isfinite(end):
                    continue
                lo, hi = math.ceil(start / 86400), math.floor(end / 86400) - 1
                if lo <= hi:
                    windows.append((row['account_id'], lo, hi))
            try:
                rows = self.repository.contradicted_observations(windows, CORROBORATION_TOLERANCE_DAYS)
                path = self.files.publish(rows, watermark) if rows else None

                @finalizer
                def publish():
                    with self.guard():
                        # No provider wait or handoff separates selection from
                        # this publication. Keep the repair receipt with deletion.
                        if rows:
                            self.repository.delete_observations([row['id'] for row in rows])
                            logger.info('repair: purged %d contradicted YouTube observations; recoverable from %s',
                                        len(rows), path)
                        self.repository.save_verified_imports_repaired(watermark)
                publish()
            except Exception:
                logger.warning('repair skipped; history preserved, no successful purge recorded', exc_info=True)
                return

