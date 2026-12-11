"""Bounded current graph and flat membership grooming in one publication."""
from collections import defaultdict
import json
import logging
from time import monotonic

from yt_playlist.core.activity import (WorkBudgetExceeded, cancellable_work, check_stopping,
                                       work_budget)
from yt_playlist.core.worker_coordinator import checkpoint
from yt_playlist.library import command_hooks
from yt_playlist.rec import (group_assignment, group_balance, group_fission, group_graph, group_grooming, group_names,
                             group_neighbors, group_similarity, live_group_seed)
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
            before = command_hooks.group_snapshot(store)
            live_group_queries.ensure_scoped_rows(store.conn)
            live_group_seed.publish(store.conn, prepared, library, now)

        checkpoint()
        published = snapshot.publish(publish)
        if published:
            command_hooks.groups_changed(store, before)
        return published


def _revisions(evidence, library, memberships, states, neighbors, sizes, pending,
               *, after, cycle, now, batch=group_graph.GROOM_BATCH, existing_names=(), metadata=None,
               diagnostics=None, neighbors_many=None):
    """Score one sweep slice and propose checked moves without writing storage."""
    index = group_neighbors.NeighborIndex(evidence)
    start = next((place for place, key in enumerate(index.keys) if key > after), len(index.keys))
    fingerprints = group_graph._fingerprints(evidence)
    by_id = {recording_id: key for key, (recording_id, _artist) in library.items()}
    positions = {key: place for place, key in enumerate(index.keys)}
    # Replacement audio protects the saved graph, not first membership. An
    # unassigned song can follow its last supported links without rescoring
    # either endpoint or marking the replacement inputs as groomed.
    edge_cache = {}

    def prefetch_neighbors(recording_ids):
        if neighbors_many is None:
            return
        missing = [rid for rid in recording_ids if rid not in edge_cache]
        if missing:
            edge_cache.update(neighbors_many(missing))

    def cached_neighbors(recording_id):
        if recording_id not in edge_cache:
            edge_cache[recording_id] = neighbors(recording_id)
        return edge_cache[recording_id]

    pending_unassigned = [
        (place, library[key][0]) for place, key in enumerate(index.keys)
        if library[key][0] in pending and memberships.get(key) is None
    ]
    if pending_unassigned:
        prefetch_neighbors([rid for _place, rid in pending_unassigned])
    saved = {}
    for place, recording_id in pending_unassigned:
        links = {positions[by_id[other]]: group_similarity.LikenessScore(value, support, ('saved_neighbor',))
                 for other, value, support in cached_neighbors(recording_id)
                 if support > 0 and other in by_id and by_id[other] in positions}
        if links:
            saved[place] = links
    # Balance is the dominant requirement. Reserve both size tails and process
    # their joins/splits before polishing individual membership. Perfect sound
    # coherence must not prevent a useful balance step; cyclic passes refine it.
    # Changed inputs and the rotating sweep still retain separate slots.
    sweep_slots = max(1, batch // 4) if batch > 1 else 0
    large, small = group_balance.candidates(
        index.keys, library, memberships, states, sizes, pending, batch // 4)
    priority = list(dict.fromkeys(large + small))
    priority_set = set(priority)
    changed = [place for place, key in enumerate(index.keys)
               if (library[key][0] not in pending or place in saved) and (
                   (state := states(library[key][0])) is None
                   or place in saved or state[1] != fingerprints[key])]
    # Prefer unassigned changed recordings before refining grouped ones.
    # Queued provider work runs in separate coordinator turns and does not
    # reorder or suppress grooming; completed updates change the fingerprint
    # and receive a prompt visit on a later pass.
    changed.sort(key=lambda place: memberships.get(index.keys[place]) is not None)
    changed = [place for place in changed if place not in priority_set]
    changed_limit = max(0, batch - sweep_slots - len(priority))
    more_changed = len(changed) > changed_limit
    changed = changed[:changed_limit]
    chosen_set = set(priority + changed)
    periodic = []
    last = after
    periodic_budget = batch - len(chosen_set)
    if periodic_budget:
        for place in range(start, len(index.keys)):
            last = index.keys[place]
            if place not in chosen_set and (library[last][0] not in pending or place in saved):
                periodic.append(place)
            if place - start + 1 >= periodic_budget:
                break
    selected = priority + changed + periodic
    prefetch_neighbors([library[index.keys[place]][0] for place in selected])
    # Replacement audio must settle before replacing its last supported links.
    # Other queued enrichment does not prevent using current prepared peers.
    # Group size pressure still counts all scoped members through the SQL query.
    members = defaultdict(list)
    for place, key in enumerate(index.keys):
        if (group := memberships.get(key)) is not None and library[key][0] not in pending:
            members[group].append(place)
    previous, votes, explored = {}, {}, {}
    diagnostics = diagnostics if diagnostics is not None else defaultdict(int)
    score = group_similarity.likeness_pair

    def incident(source):
        if source not in previous:
            recording_id = library[index.keys[source]][0]
            previous[source] = [positions[by_id[other]] for other, _score, _support in
                cached_neighbors(recording_id) if other in by_id and by_id[other] in positions]
        return previous[source]

    def nominate(source):
        if source in saved:
            return saved[source]
        if source not in votes:
            recording_id = library[index.keys[source]][0]
            state = states(recording_id)
            digest = fingerprints[index.keys[source]]
            cursor = state[2] if state is not None and state[1] == digest else 0
            explored[source] = {}
            votes[source], _inspected = group_neighbors.local_edges(
                index, source, incident(source), memberships, {source: cursor}, explored[source])
            votes[source] = {other: value for other, value in votes[source].items()
                             if library[index.keys[other]][0] not in pending}
            explored[source] = {other: value for other, value in explored[source].items()
                                if library[index.keys[other]][0] not in pending}
        return votes[source]

    def crossing_candidates(source):
        nominate(source)
        return explored[source]

    def placement(source, chosen, cursor):
        observed = [group_grooming.NeighborEvidence(
            memberships.get(index.keys[other]), index.rows[other].artist, score)
            for other, score in chosen.items()]
        return group_grooming.select_placement(
            index.rows, source, memberships.get(index.keys[source]), observed,
            sizes, members, chosen, cursor=cursor, scorer=score)

    initial, formations = group_assignment.plan(
        index.rows, selected, memberships, nominate, sizes=sizes,
        metadata=metadata, existing_names=existing_names, scorer=score)
    edges, updates, moves = [], [], []
    fissions = [(None, cohort, description, None) for cohort, description in formations]
    claimed = {positions[key] for cohort, _description in formations for key in cohort}
    joined = {}
    available = set(selected)
    for group in dict.fromkeys(memberships.get(index.keys[source]) for source in small):
        checkpoint()
        diagnostics['join_attempts'] += 1
        destination = group_balance.join(
            index.rows, group, members, sizes, crossing_candidates, score,
            available=available, occupied=claimed)
        if destination is not None:
            diagnostics['joined_groups'] += 1
            for place in members[group]:
                joined[place] = destination
            claimed.update(members[group])
            claimed.update(members[destination])
    splits = 0
    names = set(existing_names)
    names.update(description['name'] for _cohort, description in formations)
    for source in large:
        check_stopping()
        checkpoint()
        old_group = memberships[index.keys[source]]
        if splits >= 2:
            break
        if claimed.intersection(members[old_group]):
            continue
        diagnostics['split_attempts'] += 1
        proposal = group_fission.propose(index.rows, source, old_group, members,
                                         occupied=claimed, scorer=score)
        if proposal is None:
            continue
        diagnostics['supported_splits'] += 1
        description = group_fission.description(
            index.rows, proposal, metadata=metadata, existing_names=names)
        if description is None:
            diagnostics['unnamed_splits'] += 1
            continue
        names.add(description['name'])
        cohort = tuple(index.keys[place] for place in proposal.positions)
        fissions.append((old_group, cohort, description, proposal))
        splits += 1
        # Both halves belong to this balance step. Do not split the old full
        # cohort again or make simultaneous individual moves from either half.
        claimed.update(members[old_group])
    for source in selected:
        check_stopping()
        checkpoint()
        key = index.keys[source]
        recording_id = library[key][0]
        state = states(recording_id)
        old_group, old_digest, old_cursor = state if state is not None else (None, None, 0)
        digest = fingerprints[key]
        cursor = old_cursor if old_digest == digest else 0
        if recording_id in pending:
            if source in initial:
                destination = initial[source]
                moves.append((key, None, destination, None))
                updates.append((recording_id, old_group, destination, old_digest, old_cursor))
            continue
        chosen = {other: score for other, score in nominate(source).items()
                  if library[index.keys[other]][0] not in pending}
        # An edge remains traversable while either endpoint nominates it.
        for other in incident(source):
            if (library[index.keys[other]][0] not in pending
                    and other not in chosen and source in nominate(other)):
                chosen[other] = nominate(other)[source]
        rows = tuple(group_graph._edge_row(key, index.keys[other], round(score.score * 1000),
                                          round(score.support * 1000), library, fingerprints, now)
                     for other, score in chosen.items())
        edges.append((recording_id, rows))
        destination = old_group
        if source in joined:
            destination = joined[source]
            moves.append((key, old_group, destination, 'small-group-consolidation'))
        elif source in initial:
            destination = initial[source]
            moves.append((key, None, destination, None))
        elif source not in claimed and old_group is not None and recording_id not in pending and not any(
                library[index.keys[other]][0] in pending for other in chosen):
            selected_move = placement(source, chosen, cursor)
            if selected_move is not None:
                destination = selected_move[0].group
                moves.append((key, old_group, destination, selected_move[1]))
                claimed.add(source)
        updates.append((recording_id, old_group, destination, digest, cursor + 1))

    # A change outside the sweep window does not advance its watermark.
    completed = not more_changed and (start == len(index.keys) or last == index.keys[-1])
    cursor = {'after': '' if completed else last,
              'cycle': cycle + int(completed), 'at': now}
    return edges, updates, cursor, moves, fissions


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
        edges, updates, cursor, moves, fissions = _revisions(
            evidence, library, memberships, states, neighbors, sizes, pending,
            after=progress.get('after', ''), cycle=progress.get('cycle', 0), now=now,
            existing_names=names, metadata=metadata, diagnostics=diagnostics,
            neighbors_many=neighbors_many)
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

        before = None

        def publish():
            nonlocal before
            written_ids = {row[0] for row in updates}
            written_ids.update(endpoint for _recording, rows in edges for row in rows for endpoint in row[:2])
            written_ids.update(library[key][0] for _source, cohort, _description, _proposal in fissions
                               for key in cohort)
            live_group_queries.require_current_recordings(store.conn, written_ids)
            before = command_hooks.group_snapshot(store)
            live_group_queries.ensure_scoped_rows(store.conn)
            for recording_id, rows in _coherent_edges(edges):
                recording_neighbor_edges.replace_incident(
                    store.conn, recording_id, rows, pending_audio=pending)
            for recording_id, expected, destination, digest, next_cursor in updates:
                if not live_group_queries.advance(store.conn, recording_id, expected,
                                                  destination=destination, digest=digest,
                                                  cursor=next_cursor):
                    raise ValueError('Live group membership changed during grooming publication')
            for source_group, cohort, description, _proposal in fissions:
                destination = live_group_queries.create_group(store.conn, description, now)
                live_group_queries.move_cohort(
                    store.conn, [library[key][0] for key in cohort], source_group, destination,
                    reset_progress=source_group is not None)
            live_group_queries.refresh_definitions(store.conn, descriptions)
            worker_settings.save(store.conn, group_graph.GROOM_CURSOR,
                                 json.dumps(cursor, separators=(',', ':')))

        # Calculations may hand off; the complete publication below may not.
        # New evidence belongs to the next pass. Concrete membership conflicts
        # still fail atomically rather than publishing half a grouping update.
        checkpoint()
        published = snapshot.publish(publish)
        if published:
            command_hooks.groups_changed(store, before)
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
        return published
