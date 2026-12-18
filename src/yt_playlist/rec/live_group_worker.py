"""Bounded current graph and flat membership grooming in one publication."""
from collections import defaultdict
import json
import logging
from time import monotonic

from yt_playlist.core.activity import WorkBudgetExceeded, cancellable_work, work_budget
from yt_playlist.core.worker_coordinator import checkpoint, finalize
from yt_playlist.library import mix_listening
from yt_playlist.rec import group_graph, group_grooming, group_names, live_group_seed
from yt_playlist.repos import (group_neighbor_inputs, live_group_queries,
                              recording_neighbor_edges, worker_settings)


log = logging.getLogger(__name__)


def seed(store, now):
    """Create the first flat partition after Library evidence becomes useful."""
    with store.read_snapshot() as snapshot:
        reader = snapshot.store
        if live_group_queries.definitions(reader.conn):
            return False
        evidence, library = group_graph._evidence(reader)
        keys = [row.sound.key for row in evidence]
        metadata = group_neighbor_inputs.recording_descriptions(reader.conn, keys)
        prepared = live_group_seed.plan(evidence, metadata=metadata)
        if not prepared:
            return False

        before = None

        def publish():
            nonlocal before
            live_group_queries.require_current_recordings(
                store.conn, (library[key][0] for _description, keys in prepared for key in keys))
            before = store.command_hooks.group_snapshot()
            live_group_queries.ensure_scoped_rows(store.conn)
            live_group_seed.publish(store.conn, prepared, library, now)

        checkpoint()
        published = snapshot.publish(publish)
        if published:
            store.command_hooks.groups_changed(before)
    if published:
        mix_listening.refresh_group_shares(store, now)
    return published


def _coherent_edges(revisions):
    """Keep a new link nominated by either endpoint in one publication batch."""
    by_source = {recording_id: {(row[0], row[1]): row for row in rows}
                 for recording_id, rows in revisions}
    for recording_id, rows in revisions:
        for row in rows:
            other = row[1] if row[0] == recording_id else row[0]
            if other in by_source:
                by_source[other][row[0], row[1]] = row
    return [(recording_id, tuple(by_source[recording_id].values()))
            for recording_id, _rows in revisions]


def groom_batch(store, now):
    """One resumable turn within the shared 120-second/ten-minute allowance."""
    if not group_graph.groom_due(store, now):
        return False
    remaining = group_graph.groom_remaining(store, now)
    started = monotonic()
    try:
        with work_budget(remaining):
            # Enrichment and grooming are coordinator turns, never concurrent
            # workers. Use committed evidence now and incorporate later provider
            # results next cycle; do not recreate a mutual-admission scheduler.
            return _groom_batch(store, now)
    except WorkBudgetExceeded:
        log.info('Group grooming runtime allowance exhausted; keeping committed progress')
        return False
    finally:
        # Shutdown or a discarded publication still consumed runtime. Charge
        # outside the cancelled calculation without advancing its sweep cursor.
        with cancellable_work(lambda: False, stop_on_shutdown=False):
            group_graph.record_groom_runtime(store, now, monotonic() - started)


class _LazyDescriptions(dict):
    """Fetch catalog descriptions only for recordings touched by a grooming batch."""

    def __init__(self, conn):
        super().__init__()
        self._conn = conn
        self._missing = set()

    def prefetch(self, keys):
        wanted = [key for key in dict.fromkeys(keys) if key not in self and key not in self._missing]
        if not wanted:
            return
        loaded = group_neighbor_inputs.recording_descriptions(self._conn, wanted)
        self.update(loaded)
        self._missing.update(key for key in wanted if key not in loaded)

    def get(self, key, default=None):
        if key not in self and key not in self._missing:
            self.prefetch((key,))
        return super().get(key, default)

    def __getitem__(self, key):
        if key not in self and key not in self._missing:
            self.prefetch((key,))
        return super().__getitem__(key)


def _discard_staged_descriptions(store, staged):
    if staged is None or staged[0] != 'reserved':
        return

    def _discard():
        with store._lock:
            live_group_queries.discard_reserved_descriptions(store.conn, staged[1])

    try:
        finalize(_discard)
    except Exception:
        pass


def _stage_descriptions(store, reader, definitions, descriptions, new_fissions):
    prepared = live_group_queries.prepare_descriptions(reader.conn, definitions, descriptions, new_fissions)
    if prepared is None or prepared[0] == 'unchanged':
        return prepared
    _, encoded, digest, size = prepared

    def _reserve():
        with store._lock:
            return live_group_queries.reserve_descriptions(store.conn, digest, size)

    identity, path = finalize(_reserve)
    try:
        live_group_queries.write_reserved_descriptions(path, encoded, digest)
    except BaseException:
        _discard_staged_descriptions(store, ('reserved', identity, digest, size))
        raise
    return ('reserved', identity, digest, size)


def _groom_batch(store, now):
    """Commit edge revisions, supported moves and exploration progress together."""
    # Grooming is cyclic: always apply completed work. Listens, provider updates
    # and edits arriving during calculation belong to the next pass. Changed
    # fingerprints prioritize refinement; they must not veto this publication.
    with store.read_snapshot() as snapshot:
        reader = snapshot.store
        evidence, library = group_graph._evidence(reader)
        memberships = live_group_queries.membership_ids(reader.conn)
        sizes = live_group_queries.group_sizes(reader.conn)
        definitions = live_group_queries.definitions(reader.conn)
        names = {group['name'] for group in definitions}
        progress = group_graph._cursor(reader)
        pending = recording_neighbor_edges.pending_audio_remeasurement(reader.conn)
        metadata = _LazyDescriptions(reader.conn)
        states = live_group_queries.member_states(reader.conn).get
        limit = len(evidence)
        neighbors = lambda recording_id: recording_neighbor_edges.neighbors(
            reader.conn, recording_id, limit=limit)
        neighbors_many = lambda recording_ids: recording_neighbor_edges.neighbors_many(
            reader.conn, recording_ids, limit=limit)
        diagnostics = defaultdict(int)
        inputs = group_grooming.GroomingInputs(
            evidence, library, memberships, states, neighbors, sizes, pending, neighbors_many)
        edges, updates, cursor, moves, fissions = group_grooming.plan_batch(
            inputs,
            after=progress.get('after', ''), cycle=progress.get('cycle', 0), now=now,
            existing_names=names, metadata=metadata, diagnostics=diagnostics)
        # Keep admission accounting across successful publications and restart.
        cursor.update({key: progress[key] for key in ('window_at', 'runtime') if key in progress})
        first_visits = sum((state := states(row[0])) is None or state[1] is None
                           for row in updates)
        renamed_memberships = dict(memberships)
        for key, _source, destination, _reason in moves:
            renamed_memberships[key] = destination
        for _source, cohort, _description, _proposal in fissions:
            for key in cohort:
                renamed_memberships[key] = None
        affected_groups = set()
        for _recording_id, old_group, destination, _digest, _next_cursor in updates:
            if old_group is not None:
                affected_groups.add(old_group)
            if destination is not None:
                affected_groups.add(destination)
        for _key, source_group, destination, _reason in moves:
            if source_group is not None:
                affected_groups.add(source_group)
            if destination is not None:
                affected_groups.add(destination)
        for source_group, _cohort, _description, _proposal in fissions:
            if source_group is not None:
                affected_groups.add(source_group)
        affected_definitions = [group for group in definitions if group['id'] in affected_groups]
        untouched_names = [group['name'] for group in definitions if group['id'] not in affected_groups]
        if affected_definitions:
            metadata.prefetch(key for key, gid in renamed_memberships.items() if gid in affected_groups)
        descriptions = group_names.refreshed_live(
            evidence, renamed_memberships, affected_definitions, metadata=metadata,
            reserved=(*untouched_names,
                      *(description['name'] for _source, _cohort, description, _proposal in fissions)))

        import uuid as _uuid

        fission_keys = [_uuid.uuid4().hex for _ in fissions]
        staged_descriptions = (
            _stage_descriptions(
                store,
                reader,
                definitions,
                descriptions,
                list(zip(fission_keys, (description for _source, _cohort, description, _proposal in fissions))),
            )
            if (descriptions or fissions)
            else None
        )
        before = None

        def publish():
            nonlocal before
            written_ids = {row[0] for row in updates}
            written_ids.update(endpoint for _recording, rows in edges for row in rows for endpoint in row[:2])
            written_ids.update(library[key][0] for _source, cohort, _description, _proposal in fissions
                               for key in cohort)
            live_group_queries.require_current_recordings(store.conn, written_ids)
            before = store.command_hooks.group_snapshot()
            live_group_queries.ensure_scoped_rows(store.conn)
            for recording_id, rows in _coherent_edges(edges):
                recording_neighbor_edges.replace_incident(
                    store.conn, recording_id, rows, pending_audio=pending)
            for recording_id, expected, destination, digest, next_cursor in updates:
                if not live_group_queries.advance(store.conn, recording_id, expected,
                                                  destination=destination, digest=digest,
                                                  cursor=next_cursor):
                    raise ValueError('Live group membership changed during grooming publication')
            for ext_key, (source_group, cohort, description, _proposal) in zip(fission_keys, fissions, strict=True):
                destination = live_group_queries.create_group(
                    store.conn, description, now, external_key=ext_key, write_file=staged_descriptions is None
                )
                live_group_queries.move_cohort(
                    store.conn, [library[key][0] for key in cohort], source_group, destination,
                    reset_progress=source_group is not None)
            live_group_queries.refresh_definitions(
                store.conn, descriptions, write_file=staged_descriptions is None
            )
            live_group_queries.commit_staged_descriptions(store.conn, staged_descriptions)
            from yt_playlist.repos.state_document_files import WORKERS
            WORKERS.write(store.conn, group_graph.GROOM_CURSOR, cursor)

        # Calculations may hand off; the complete publication below may not.
        # New evidence belongs to the next pass. Concrete membership conflicts
        # still fail atomically rather than publishing half a grouping update.
        published = False
        try:
            checkpoint()
            published = snapshot.publish(publish)
        finally:
            if not published:
                _discard_staged_descriptions(store, staged_descriptions)
        if published:
            store.command_hooks.groups_changed(before)
            log.info('Group grooming published: %s recordings (%s first visits), '
                     '%s moves, %s new groups; %s join attempts (%s joined), '
                     '%s split attempts (%s supported, %s unnamed); '
                     '%s awaiting replacement audio',
                     len(updates), first_visits,
                     len(moves), len(fissions),
                     diagnostics['join_attempts'], diagnostics['joined_groups'],
                     diagnostics['split_attempts'], diagnostics['supported_splits'],
                     diagnostics['unnamed_splits'],
                     len(pending & {recording_id for recording_id, _artist in library.values()}))
    if published and (fissions or any(old != new for _, old, new, _, _ in updates)):
        mix_listening.refresh_group_shares(store, now)
    return published
