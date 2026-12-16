"""Shared base for the per-domain DAOs split out of the former Store god class.

Each DAO is scoped to one domain. Writers use the coordinator's connection and
its re-entrant lock. HTTP reads use the request's independent query-only reader;
other read callers reuse an enclosing reader or open a bounded read connection.
Never borrow an idle writer for a read or retry a query-only failure as a write.
"""
from functools import wraps

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.db_diagnostics import database_operation
from yt_playlist.core.db_locks import synchronized

# Default display group for generated playlists. Policy lives in playlist_provenance;
# changing a group never changes taste eligibility. Only explicit adoption lifts quarantine.
# Quarantine controls which generated sources supply learning evidence. A track's
# membership in a generated playlist must never exclude it from recommendations.
#
# TWO TIERS OF SIGNAL. Conflating them is the trap, in both directions:
#
#   TRACK-LEVEL taste signal
#     Generated starts supply no positive evidence. A completed generated play supplies weaker
#     listening evidence in all four taste layers. Training still applies quarantine.
#
#   MODE-LEVEL selection signal (playlist mode picks, Home rotation offers, ledger_mode_plays)
#     RETAINED DELIBERATELY. Each generated playlist is built from one taste mode, so choosing to play
#     it is weak evidence for THAT MODE at the top of the model stack (it feeds the Thompson sampler
#     via rec.mode_eval.mode_bandit_stats). It is evidence about the mode, never about the tracks.
#     Do not "fix" this tier by quarantining it: that deletes the only non-circular signal we have.
GENERATED_GROUP = "Generated"


def snapshot_read(method):
    """Default for substantial read-only analytics on committed data.

    Reuse an enclosing reader or transaction. Otherwise use a bounded private
    reader without the revision bookkeeping needed for guarded publication.
    """
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        from yt_playlist.core.db_context import request_view

        with database_operation(method.__qualname__):
            if (view := request_view(self._store)) is not None:
                # Rebind the whole repository, not just conn/_lock. Captured
                # repositories also access Store collaborators such as revision
                # trackers, which retain their owning connection and lock. A
                # request must never consult the writer's tracker or cache.
                return wrapper(type(self)(view), *args, **kwargs)
            if (getattr(self._store, "_read_only", False)
                    or getattr(self._lock, 'held_by_current_thread', False)):
                with self._lock:
                    check_cancellable_work()
                    return method(self, *args, **kwargs)
            with self._store.read_view() as view:
                reader = type(self)(view)
                return wrapper(reader, *args, **kwargs)
    return wrapper


def lookup_read(method):
    """Indexed reads use the same independent-reader contract as other reads."""
    return snapshot_read(method)


def _include_table_reads(reads, tables):
    tokens = set()
    record_keys = getattr(reads, '_record_keys', {})
    for table in tables:
        scope = record_keys.get(table)
        if scope is not None:
            keys, _ = scope
            for key in keys:
                tokens.add((table, key))
        else:
            tokens.add((table, ''))
    reads.include(tokens)


class Repo:
    """Base for domain DAOs: bind the Store's connection + lock (constructor injection)."""
    def __init__(self, db):
        self._store = db

    def _epoch_cached(self, attr_name, tables, compute):
        if not getattr(self.conn, '_is_reader', False):
            return compute()
        source = getattr(self._store, '_evidence_source', self._store)
        db_epoch = getattr(source, 'db_epoch', None)
        stamp = db_epoch(self.conn) if db_epoch is not None else None
        reads = getattr(self._store, '_snapshot_reads', None)
        if stamp is not None:
            entry = getattr(source, attr_name, None)
            if entry is not None and entry[0] == stamp:
                if reads is not None:
                    _include_table_reads(reads, tables)
                return entry[1]
        value = compute()
        if stamp is not None and db_epoch(self.conn) == stamp:
            setattr(source, attr_name, (stamp, value))
        return value

    @property
    def _lock(self):
        return self._store._lock

    @property
    def conn(self):
        # Long-lived application consumers retain repositories across database
        # replacement. Follow this Store's current connection; snapshot Stores
        # still own their separate pinned connection and generation checks.
        return self._store.conn

    @property
    def entry_artists_table(self):
        return 'entry_artists'

    @property
    def album_tracks_table(self):
        return 'album_tracks'
