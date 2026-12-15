"""Canonical embedding owners and atomic publication of a single basis per space.

Text keys are accepted at the repository boundary. They are resolved before a
write; stored relationships and joins always use recording or artist IDs.
"""
from contextlib import nullcontext
import math
import time
import uuid

from yt_playlist.core.embedding_policy import Publication, SPACES, descriptor, dimensions, model_dimensions, version
from yt_playlist.repos import embedding_files
from yt_playlist.repos.embedding_file_references import (
    count, current_orders, head, install_publication as publish_prepared,
    owner, retracted_subjects, row_facts,
)


def rows(conn, name, *, keys=None):
    kind, _space, _table, _column = descriptor(name)
    return embedding_files.load_many(conn, kind, row_facts(conn, name, keys=keys))


def prepare(conn, name, upserts, removed=(), *, replace=False, model_version=None, now=None):
    """Resolve owners, ordering and immutable bytes on the guarded reader."""
    kind, _space, _table, _column = descriptor(name)
    admitted, seen, size = [], set(), None
    for key, vector in upserts:
        subject = owner(conn, kind, key)
        if subject in seen:
            raise ValueError('Duplicate training vector owner')
        seen.add(subject)
        dim = dimensions(vector)
        if size is not None and dim != size:
            raise ValueError('Mixed dimensions in an embedding space')
        size = dim
        admitted.append((subject, vector))
    previous = head(conn, name)
    model_version = model_version or (previous[0] if previous and not replace else 'manual:' + uuid.uuid4().hex)
    now = time.time() if now is None else now
    if type(now) not in (int, float) or not math.isfinite(now):
        raise ValueError('Embedding publication time must be finite')
    retracted = retracted_subjects(conn, kind, removed)
    files = None
    if admitted:
        orders, order = {}, 0
        if not replace:
            subjects = [subject for subject, _vector in admitted]
            orders, order = current_orders(conn, name, subjects, retracted)
        # Retractions happen before appending new rows, as in the writer API.
        for subject in retracted:
            orders.pop(subject, None)
        values = []
        for subject, vector in admitted:
            previous_order = orders.get(subject)
            if previous_order is None:
                order += 1
            values.append((subject, vector, now, previous_order if previous_order is not None else order))
        files = embedding_files.prepare(conn, kind, size, values)
    return Publication(name, model_version, tuple(admitted), tuple(retracted), replace, now, size, files)


def publish(conn, name, upserts, removed=(), *, replace=False, model_version=None, now=None):
    """Caller owns the transaction; validate before removing the previous basis."""
    if not conn.in_transaction:
        raise RuntimeError('Embedding publication requires an outer transaction')
    publish_prepared(conn, prepare(conn, name, upserts, removed,
                                  replace=replace, model_version=model_version, now=now))


from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.db_context import request_view
from yt_playlist.core.db_diagnostics import database_operation
from yt_playlist.core.db_reads import read_view
from yt_playlist.core.db_revisions import column_group_reads
from yt_playlist.core.sql import chunked, in_placeholders
from yt_playlist.repos import artist_catalog as _artists
from yt_playlist.repos import embedding_file_references as _references
from yt_playlist.repos.base import Repo as _Repo, lookup_read, synchronized


class EmbeddingRepo(_Repo):
    @lookup_read
    def rows(self, name, keys=None):
        with column_group_reads(self._store, 'recordings', 'identity'):
            if keys is None:
                return _references.row_facts(self.conn, name, keys=None)
            unique = list(dict.fromkeys(keys))
            if not unique:
                return []
            if len(unique) <= 500:
                return _references.row_facts(self.conn, name, keys=unique)
            rows = []
            for batch in chunked(unique):
                rows.extend(_references.row_facts(self.conn, name, keys=batch))
            return rows

    @lookup_read
    def head(self, name):
        return _references.head(self.conn, name)

    def count(self, name):
        # Counting references never opens vector files. Keep any enclosing
        # request snapshot or transaction, including its uncommitted changes.
        with database_operation('EmbeddingRepo.count'):
            source = request_view(self._store) or self._store
            if source._read_only or source._lock.held_by_current_thread:
                with source._lock:
                    check_cancellable_work()
                    return _references.count(source.conn, name)
            # One SELECT needs no pinned transaction. Use the ordinary pool
            # even when a concurrent request has borrowed its last reader.
            with read_view(source, source._make_reader, retain_files=nullcontext) as reader:
                return _references.count(reader.conn, name)

    @lookup_read
    def subjects(self, kind, keys, *, retired=False):
        result = {}
        for key in keys:
            if kind == 'recording':
                current = '' if retired else ' AND r.redirect_recording_id IS NULL'
                with column_group_reads(self._store, 'recordings', 'identity'):
                    row = self.conn.execute('SELECT r.id FROM recordings r WHERE r.identity_key=?' + current, (key,)).fetchone()
                result[key] = row[0] if row else None
            elif retired and str(key).startswith('@artist:'):
                result[key] = int(key[8:])
            else:
                subject = _artists.lookup(self.conn, key)
                if isinstance(key, int) or str(key).startswith('@artist:'):
                    try:
                        supplied = int(str(key).removeprefix('@artist:'))
                    except ValueError:
                        supplied = None
                    if supplied != subject:
                        subject = None
                result[key] = subject
        return result

    @lookup_read
    def insertion_orders(self, kind, space, subjects, removed):
        logical, column = _references.relation(kind), kind + '_id'
        orders = {}
        for batch in chunked(subjects):
            orders.update(self.conn.execute(f'SELECT {column},insertion_order FROM {logical} '
                'WHERE space=? AND ' + column + ' IN (' + in_placeholders(batch) + ')', (space, *batch)))
        removed = [subject for subject in removed if subject is not None]
        excluded = (' AND ' + column + ' NOT IN (' + in_placeholders(removed) + ')') if removed else ''
        order = self.conn.execute(f'SELECT COALESCE(MAX(insertion_order),0) FROM {logical} '
                                  'WHERE space=?' + excluded, (space, *removed)).fetchone()[0]
        return orders, order

    @synchronized
    def publish(self, publications):
        with self.conn.atomic():
            for publication in publications:
                _references.install_publication(self.conn, publication)

    @synchronized
    def file_required(self, kind, reference):
        if kind not in ('recording', 'artist'):
            raise ValueError('Invalid embedding owner')
        return self.conn.execute(f'SELECT 1 FROM {kind}_embedding_files WHERE publication=? LIMIT 1',
                                 (reference,)).fetchone() is not None

    def assert_reader(self):
        if not getattr(self._store, '_read_only', False):
            raise RuntimeError('Training changes require a read snapshot')
