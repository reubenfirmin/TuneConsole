"""Repair coarse YouTube history only with verified import coverage and a published backup.

Event timestamps describe observations, not an export's account scope or completeness. Ordinary
Takeout imports therefore never authorize deletion. Older daily rows also lack source proof and
are preserved; only observations known to come solely from YouTube's history window are eligible.
"""
import json
import logging
import math
import os
from pathlib import Path
import tempfile
import time

from yt_playlist.core import paths
from yt_playlist.repos import listening_repair
from yt_playlist.core.connection import reserve_writer

CORROBORATION_TOLERANCE_DAYS = 1

logger = logging.getLogger(__name__)


def takeout_windows(conn, account_id):
    """Whole UTC days covered by each verified import; never bridge disjoint imports.

    Both partial boundary days are excluded. Observed first/last event times are deliberately
    unused: neither can establish the interval during which missing events are meaningful.
    """
    windows = []
    for row in listening_repair.verified_imports(conn):
        if row['account_id'] != account_id:
            continue
        start, end = row['coverage_start'], row['coverage_end']
        if not math.isfinite(start) or not math.isfinite(end):
            continue
        lo, hi = math.ceil(start / 86400), math.floor(end / 86400) - 1
        if lo <= hi:
            windows.append((lo, hi))
    return windows


def _publish_backup(backup_path, rows):
    """Publish complete, flushed JSONL atomically without overwriting earlier recovery evidence."""
    path = Path(backup_path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix='.phantom-history-', delete=False) as fh:
            temporary = Path(fh.name)
            for row in rows:
                fh.write(json.dumps(dict(row)) + '\n')
            fh.flush()
            os.fsync(fh.fileno())
        os.link(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def purge_phantom_history(conn, backup_path=None) -> int:
    """Delete contradicted YouTube observations after publishing their complete recovery file.

    Own the transaction: failures roll back every deletion. Refuse an outstanding caller transaction
    rather than committing unrelated work or allowing a later caller commit to publish a failed purge.
    Callers sharing a Store connection must hold its lock (run_once does this).
    """
    if conn.in_transaction:
        raise ValueError('History repair requires its own transaction')
    try:
        reserve_writer(conn)
        rows = {}
        for ident in {r['account_id'] for r in listening_repair.verified_imports(conn)}:
            for lo, hi in takeout_windows(conn, ident):
                for row in listening_repair.phantom_rows(conn, ident, lo, hi, tolerance=CORROBORATION_TOLERANCE_DAYS):
                    rows[row['id']] = row
        if not rows:
            conn.rollback()
            return 0
        if backup_path is None:
            raise ValueError('History repair requires a recovery backup; nothing was deleted')
        _publish_backup(backup_path, rows.values())
        listening_repair.delete_observations(conn, rows)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    logger.info('repair: purged %d contradicted YouTube observations; recoverable from %s',
                len(rows), backup_path)
    return len(rows)


def run_once(store) -> None:
    """Repair once per verified import, leaving ordinary, incomplete imports non-destructive."""
    store.history.repair_verified_imports()


class HistoryRepairFiles:
    def publish(self, rows, watermark):
        path = paths.backups_dir() / f'phantom_history_purge_{watermark}_{time.time_ns()}.jsonl'
        _publish_backup(path, rows)
        return path
