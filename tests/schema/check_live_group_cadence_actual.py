"""Measure a full runtime allowance through normal group jobs on a private Library."""

from contextlib import closing
import json
import logging
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.controllers.recommendation_jobs import GroupCommands
from yt_playlist.core.read_role import background_reads
from yt_playlist.core.store import Store
from yt_playlist.rec import group_graph, live_group_worker
from yt_playlist.repos import group_neighbor_inputs, live_group_queries


def test_groom_progress_survives_restart_and_uses_ten_minute_runtime_allowance():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed Library snapshot')

    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = time.time()
        assert not group_graph.initial_due(store)
        previous = group_graph._cursor(store)
        first_at = max(now, previous.get('window_at', 0) + group_graph.GROOM_INTERVAL)
        before = live_group_queries.member_states(store.conn)
        queued = group_neighbor_inputs.pending_grooming_evidence(store.conn)
        pools = [tuple(row) for row in store.conn.execute('SELECT id FROM recommendation_pools')]
        ranks = store.conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0]
        turns = []

        def turn(owner, at):
            states = live_group_queries.member_states(owner.conn)
            started = time.perf_counter()
            commands = GroupCommands(owner, lambda: at, lambda _name, fn, *args: fn(*args),
                                     lambda: False, logging.getLogger(__name__))
            with background_reads():
                assert commands.prepare().state == 'ready'
            elapsed = time.perf_counter() - started
            updated = live_group_queries.member_states(owner.conn)
            visited = {key for key, state in updated.items()
                       if state[1] is not None and state != states.get(key)}
            turns.append({'at': at, 'seconds': elapsed, 'visits': len(visited),
                          'first_visits': sum(key not in states or states[key][1] is None
                                              for key in visited),
                          'cursor': group_graph._cursor(owner)})

        turn(store, first_at)
        first = group_graph._cursor(store)
        assert first['after']
        assert first['at'] == first_at
        assert first['cycle'] == previous.get('cycle', 0)
        assert first['window_at'] == first_at
        assert 0 < first['runtime'] < group_graph.GROOM_RUNTIME

    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        assert group_graph._cursor(store) == first
        # Normal scheduler admission yields between turns and permits another
        # start a minute later, rather than waiting another ten minutes.
        for offset in range(60, group_graph.GROOM_INTERVAL, 60):
            if not group_graph.groom_due(store, first_at + offset):
                break
            turn(store, first_at + offset)
        progress = group_graph._cursor(store)
        # The sweep may finish a cycle and restart at an earlier key within
        # this window. Compare the full cursor, not the key alone.
        assert (progress['cycle'], progress['after']) > (first['cycle'], first['after'])
        assert sum(turn['visits'] > 0 for turn in turns) > 1
        assert progress['runtime'] >= first['runtime']
        if progress['runtime'] >= group_graph.GROOM_RUNTIME:
            assert not group_graph.groom_due(store, first_at + group_graph.GROOM_INTERVAL - 1)
        assert group_graph.groom_due(store, first_at + group_graph.GROOM_INTERVAL)
        assert group_neighbor_inputs.pending_grooming_evidence(store.conn) == queued
        assert [tuple(row) for row in store.conn.execute('SELECT id FROM recommendation_pools')] == pools
        assert store.conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0] == ranks
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()
        after = live_group_queries.member_states(store.conn)
        report.update(turns=turns, members=len(before),
                      groomed_before=sum(state[1] is not None for state in before.values()),
                      groomed_after=sum(state[1] is not None for state in after.values()),
                      queued_members=len(queued & before.keys()),
                      runtime_seconds=progress['runtime'],
                      completed_visits=sum(turn['visits'] for turn in turns),
                      successful_batches=sum(turn['visits'] > 0 for turn in turns))
        report_file('group-grooming-runtime-budget.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, sort_keys=True))


def test_playlist_writes_during_normal_grooming_keep_publishing(monkeypatch, caplog):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed Library snapshot')
    caplog.set_level(logging.DEBUG, logger='yt_playlist.core.db_snapshot')

    original_evidence = group_graph._evidence
    original_revisions = live_group_worker._revisions
    captured = {}
    turns = []
    phase = 'mirror'

    def evidence(reader):
        rows, library = original_evidence(reader)
        captured.update(rows=rows, library=library, fingerprints=group_graph._fingerprints(rows))
        return rows, library

    def revisions(*args, **kwargs):
        result = original_revisions(*args, **kwargs)
        if phase == 'mirror':
            state = owner.conn.execute('''
                SELECT p.id,p.mirror_baseline FROM playlists p
                JOIN playlist_scopes s ON s.id=p.playlist_scope_id
                WHERE p.is_current=1 AND p.local_revision IS NOT NULL AND p.mirror_baseline IS NOT NULL
                  AND (s.kind='app' OR (s.kind='shared' AND p.account_id IS NOT NULL
                       AND s.provider_playlist_id NOT IN ('LM','SE')))
                ORDER BY p.id''').fetchone()
            playlist = state['id']
            baseline = json.loads(state['mirror_baseline'])
            baseline['confirmed_at'] = time.time()
            assert owner.playlists.repository.confirm_mirror(playlist, baseline)
            captured['mirror_playlist'] = playlist
        elif phase == 'provider_cooldown':
            before = group_neighbor_inputs.pending_grooming_evidence(owner.conn)
            status = owner.conn.execute("SELECT status FROM enrichment_provider_config "
                                        "WHERE provider='musicbrainz'").fetchone()[0]
            owner.enrichment_state.repository.store_integration_cooldown({
                'provider': 'musicbrainz', 'failures': 1,
                'retry_at': time.time() + 300, 'error': 'Controlled provider cooldown'})
            assert group_neighbor_inputs.pending_grooming_evidence(owner.conn) == before
            assert owner.conn.execute("SELECT status FROM enrichment_provider_config "
                                      "WHERE provider='musicbrainz'").fetchone()[0] == status
            captured['cooldown_preserved_pending_inputs'] = True
        elif phase == 'members':
            by_id = {captured['library'][row.sound.key][0]: row for row in captured['rows']}
            selected = next(recording for recording, *_rest in result[1]
                            if by_id[recording].playlists)
            row = by_id[selected]
            playlist = next(iter(row.playlists))
            sources = owner.playlists.get_playlist_track_ids(playlist)
            kept = [item[0] for item in owner.conn.execute('''
                SELECT item.track_source_id FROM playlist_items item
                JOIN track_sources source ON source.id=item.track_source_id
                WHERE item.playlist_id=? AND source.recording_id<>? ORDER BY item.position
            ''', (playlist, selected))]
            assert len(kept) < len(sources)
            owner.playlists.set_playlist_tracks(playlist, kept)
            captured.update(edited_recording=selected, edited_key=row.sound.key,
                            edited_playlist=playlist, old_fingerprint=captured['fingerprints'][row.sound.key])
        return result

    monkeypatch.setattr(group_graph, '_evidence', evidence)
    monkeypatch.setattr(live_group_worker, '_revisions', revisions)

    def turn(at):
        before = live_group_queries.member_states(owner.conn)
        started = time.perf_counter()
        commands = GroupCommands(owner, lambda: at, lambda _name, fn, *args: fn(*args),
                                 lambda: False, logging.getLogger(__name__))
        with background_reads():
            assert commands.prepare().state == 'ready'
        after = live_group_queries.member_states(owner.conn)
        visited = sum(state[1] is not None and state != before.get(key) for key, state in after.items())
        cursor = group_graph._cursor(owner)
        assert cursor['at'] == at
        assert visited
        turns.append({'change_during_calculation': phase, 'seconds': time.perf_counter() - started,
                      'visited': visited, 'cursor': cursor})

    owner = Store(path)
    with closing(owner.conn):
        owner.init_schema()
        assert not group_graph.initial_due(owner)
        first_at = max(time.time(), group_graph._cursor(owner).get('window_at', 0) + group_graph.GROOM_INTERVAL)
        turn(first_at)
        phase = 'provider_cooldown'
        turn(first_at + 60)
        phase = 'members'
        turn(first_at + 120)
        saved = group_graph._cursor(owner)

    owner = Store(path)
    with closing(owner.conn):
        owner.init_schema()
        assert group_graph._cursor(owner) == saved
        phase = 'none_after_restart'
        turn(first_at + group_graph.GROOM_INTERVAL)
        assert captured['fingerprints'][captured['edited_key']] != captured['old_fingerprint']
        edited = next(row for row in captured['rows'] if row.sound.key == captured['edited_key'])
        assert captured['edited_playlist'] not in edited.playlists
        state = live_group_queries.member_states(owner.conn)[captured['edited_recording']]
        assert not owner.conn.execute('PRAGMA foreign_key_check').fetchone()
        report.update(turns=turns, published_batches=len(turns), discarded_batches=0,
                      cooldown_preserved_pending_inputs=captured['cooldown_preserved_pending_inputs'],
                      mirror_playlist=captured['mirror_playlist'], edited_playlist=captured['edited_playlist'],
                      edited_recording=captured['edited_recording'],
                      changed_evidence_seen_after_restart=True,
                      changed_evidence_already_groomed=(state[1] == captured['fingerprints'][captured['edited_key']]))
        report_file('group-playlist-publication.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, sort_keys=True))
