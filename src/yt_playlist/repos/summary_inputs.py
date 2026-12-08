"""Revision and publication facts for explicitly supplied summary dependencies."""
from yt_playlist.repos import home_outputs, listening_outputs, recommendation_reports
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.repos import library_taste_summary
from yt_playlist.repos.base import Repo, synchronized


class SummaryInputsRepo(Repo):
    @finalizer
    @synchronized
    def capture(self, dependencies, surfaces):
        writer_lock = getattr(self._store, '_connection_lock', self._lock)
        writer_conn = getattr(self._store, '_connection', self.conn)
        with writer_lock:
            revisions = self._store._snapshot_revisions.capture(dependencies)
            external = writer_conn.execute('PRAGMA data_version').fetchone()[0]
        present = {surface for owner in (home_outputs, recommendation_reports) for surface in surfaces
                   if surface in owner.SURFACES and owner.present(self.conn, surface)}
        if library_taste_summary.KEY in surfaces and library_taste_summary.present(self.conn):
            present.add(library_taste_summary.KEY)
        if 'listening_analytics' in surfaces and listening_outputs.reference(self.conn, 'listening_analytics', ''):
            present.add('listening_analytics')
        return revisions, external, present
