"""Opt-in profile of the first On Air grid and streams on a managed library."""
from contextlib import closing
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from cProfile import Profile
from io import StringIO
import json
import random
from pstats import Stats
from threading import Event
from time import perf_counter, thread_time, time

from fastapi.testclient import TestClient
import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.core.activity import WorkClosing, cancellable_work, check_stopping
from yt_playlist.core.read_role import background_reads
from yt_playlist.core.db_context import RequestRead
from yt_playlist.controllers.recommendation_publications import RecommendationPublications
from yt_playlist.rec import group_graph, group_home, group_learning, live_group_worker
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.rec.stored_radio import PreparedRadio
from yt_playlist.repos import catalog_query, live_group_queries, recording_library
from yt_playlist.repos.radio_catalog import RadioCatalogRepo
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('scenario', ['timings', 'profile', 'grooming'])
def test_cold_radio_startup_profile_actual_library(monkeypatch, scenario):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    profiling = scenario == 'profile'
    random.seed(1719)
    measurements = []
    phases = {}

    def timed(name, function):
        def run(*args, **kwargs):
            started = perf_counter()
            try:
                return function(*args, **kwargs)
            finally:
                phase = phases.setdefault(name, {'calls': 0, 'wall_ms': 0.})
                phase['calls'] += 1
                phase['wall_ms'] += (perf_counter() - started) * 1000
        return run

    for owner, method, label in (
            (live_group_queries, 'adjacent_groups', 'group-links'),
            (live_group_queries, 'adjacency_map', 'group-frontiers'),
            (live_group_queries, 'definitions', 'group-definitions'),
            (group_learning, 'current_allocation', 'group-allocation'),
            (group_learning, 'current_state', 'group-choice-estimates'),
            (group_learning, 'compile', 'compile-group-choices'),
            (PreparedRadio, 'tracks', 'pool-reads-and-rotation'),
            (RecommendationPublications, '_candidate_facts', 'candidate-metadata'),
            (RadioCatalogRepo, 'rotation_facts', 'rotation-facts'),
            (RadioCandidates, '_energy', 'song-profiles'),
            (RadioCandidates, '_artist_credits', 'artist-credits')):
        monkeypatch.setattr(owner, method, timed(label, getattr(owner, method)))
    initialize = RadioCandidates.__init__

    def initialize_candidates(self, *args, **kwargs):
        initialize(self, *args, **kwargs)
        self.rng.seed(1719)

    monkeypatch.setattr(RadioCandidates, '__init__', initialize_candidates)

    def profile_call(name, function, *args, **kwargs):
        profile = Profile()
        started, cpu = perf_counter(), thread_time()
        result = (profile.runcall(function, *args, **kwargs) if profiling
                  else function(*args, **kwargs))
        measurements.append({'phase': name, 'wall_ms': (perf_counter() - started) * 1000,
                             'cpu_ms': (thread_time() - cpu) * 1000})
        if profiling:
            output = StringIO()
            Stats(profile, stream=output).strip_dirs().sort_stats('cumulative').print_stats(65)
            report_file(name + '.txt').write_text(output.getvalue())
        return result

    store = Store(path)
    now = time()
    with closing(store.conn):
        store.init_schema()
        store.settings.set_setting('radio_seed_offer', '{}')
        # Start independently of a captured session whose generated playlist
        # may already have been removed from the immutable library baseline.
        with store.conn.atomic():
            store.conn.execute('UPDATE radio_sessions SET selected=0 WHERE selected=1')
        app = create_app(store, dict, now_fn=lambda: now, background_work=False)
        with TestClient(app, base_url='http://localhost'):
            radio = app.state.ctx.radio
            radio.stop()
            original = radio.policy.update_directions

            def update(*args, **kwargs):
                return profile_call('first-stream-plan', original, *args, **kwargs)

            monkeypatch.setattr(radio.policy, 'update_directions', update)
            stop, grooming = Event(), Event()

            def groom():
                cursor = group_graph._cursor(store)
                when = max(now, cursor.get('at', 0) + group_graph.GROOM_INTERVAL)
                try:
                    with background_reads(), cancellable_work(stop.is_set):
                        grooming.set()
                        return live_group_worker.groom_batch(store, when)
                except WorkClosing:
                    return 'cancelled after streams ready'

            with ThreadPoolExecutor(1) as workers:
                background = radio.work.start_worker(groom, name='profile group grooming') if scenario == 'grooming' else None
                try:
                    if background:
                        assert grooming.wait(5)
                    with RequestRead(store).entered():
                        offer = profile_call('first-grid', radio.seeds)
                    assert len(offer['tracks']) == 16
                    grid_phases = {name: dict(values) for name, values in phases.items()}
                    phases.clear()
                    start = perf_counter()
                    started = radio.start(recording_key=offer['tracks'][0]['key'], menu_id=offer['menu_id'])
                    assert started['ok']
                    measurements.append({'phase': 'launch', 'wall_ms': (perf_counter() - start) * 1000})
                    first, = started['entries']
                    start = perf_counter()
                    assert radio.recording_transition(started['episode_id'], first['occurrenceId'])['ok']
                    acknowledged = perf_counter()
                    assert radio.work.wait(45)
                    ready = perf_counter()
                    streams = radio.status()['directions']
                    assert len(streams) == 4
                    assert all(len(stream['tracks']) == 6 for stream in streams)
                    measurements.extend([
                        {'phase': 'acknowledge', 'wall_ms': (acknowledged - start) * 1000},
                        {'phase': 'acknowledge-through-streams', 'wall_ms': (ready - start) * 1000}])
                finally:
                    stop.set()
                result = {'scenario': scenario, 'measurements': measurements, 'planning_phases': phases,
                          'grid_phases': grid_phases,
                          'seed': offer['tracks'][0]['key'],
                          'grooming': background.result(30) if background else None}
            report_file('radio-startup-profile.json').write_text(json.dumps(result, indent=2) + '\n')
            print(json.dumps(result, indent=2))


def test_group_adjacency_weights_current_member_evidence_actual_library():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        original_library = set(map(tuple, store.conn.execute(catalog_query.LIBRARY_RECORDINGS_SQL).fetchall()))
        maintained_library = set(map(tuple, store.conn.execute(recording_library.RECORDINGS_SQL).fetchall()))
        assert maintained_library == original_library
        previous_definitions = store.conn.execute(f'''
            SELECT g.id,g.external_key,g.current_definition,count(l.recording_id)
            FROM taste_groups g LEFT JOIN group_members m ON m.group_id=g.id
            LEFT JOIN ({catalog_query.LIBRARY_RECORDINGS_SQL}) l ON l.recording_id=m.recording_id
            WHERE g.current_definition IS NOT NULL GROUP BY g.id
            HAVING count(l.recording_id)>0 ORDER BY g.id''').fetchall()
        assert live_group_queries.definitions(store.conn) == [
            {**json.loads(raw), 'id': identity, 'group_id': key, 'size': size}
            for identity, key, raw, size in previous_definitions]
        rows = store.conn.execute(f'''
            WITH library AS ({catalog_query.LIBRARY_RECORDINGS_SQL}), scoped AS MATERIALIZED (
                SELECT m.recording_id,m.group_id FROM group_members m
                JOIN library l ON l.recording_id=m.recording_id WHERE m.group_id IS NOT NULL)
            SELECT a.group_id,b.group_id,e.recording_a_id,e.recording_b_id,e.likeness,e.evidence_support
            FROM recording_neighbor_edges e
            JOIN scoped a ON a.recording_id=e.recording_a_id
            JOIN scoped b ON b.recording_id=e.recording_b_id
            WHERE a.group_id<>b.group_id''').fetchall()
        members = Counter(row[0] for row in store.conn.execute(f'''
            SELECT m.group_id FROM group_members m JOIN ({catalog_query.LIBRARY_RECORDINGS_SQL}) l
            ON l.recording_id=m.recording_id WHERE m.group_id IS NOT NULL'''))
        strongest, endpoint_links = {}, {}
        for left, right, a, b, likeness, support in rows:
            pair = min(left, right), max(left, right)
            strongest[pair] = max(strongest.get(pair, (-1., -1.)), (likeness, support))
            if support <= 0:
                continue
            for recording in (a, b):
                endpoint = (*pair, recording)
                endpoint_links[endpoint] = max(endpoint_links.get(endpoint, (-1., -1., -1.)),
                                               (likeness * support, likeness, support))
        totals = {}
        for (left, right, _recording), (weighted, _likeness, support) in endpoint_links.items():
            values = totals.setdefault((left, right), [0., 0.])
            values[0] += weighted
            values[1] += support
        expected = {}
        for (left, right), (weighted, evidence) in totals.items():
            likeness, support = weighted / evidence, evidence / (members[left] + members[right])
            expected.setdefault(left, []).append((right, likeness, support))
            expected.setdefault(right, []).append((left, likeness, support))
        for group in expected:
            expected[group].sort(key=lambda row: (-row[1] * row[2], -row[1], -row[2], row[0]))
        started = perf_counter()
        statements = []
        store.conn.set_trace_callback(statements.append)
        try:
            adjacent = live_group_queries.adjacency_map(store.conn)
        finally:
            store.conn.set_trace_callback(None)
        query_ms = (perf_counter() - started) * 1000
        plan = [tuple(row) for row in store.conn.execute('EXPLAIN QUERY PLAN ' + statements[0])]
        assert adjacent.keys() == expected.keys()
        for group in expected:
            # Equivalent route strengths can differ at floating-point precision
            # in this independently accumulated reference. Compare by identity.
            assert {other: (likeness, support) for other, likeness, support in adjacent[group]} == {
                other: pytest.approx((likeness, support)) for other, likeness, support in expected[group]}
            assert live_group_queries.adjacent_groups(store.conn, group) == adjacent[group]
        definitions = {identity: {'key': key, 'name': json.loads(raw)['name'], 'size': size}
                       for identity, key, raw, size in previous_definitions}

        def describe(other, likeness, support):
            return {'id': other, **definitions[other], 'likeness': likeness,
                    'support': support, 'route_weight': likeness * support}

        started = perf_counter()
        home = group_home.inputs(store, time())
        cards = group_home.assemble(store, time(), 0, home)
        home_ms = (perf_counter() - started) * 1000
        started = perf_counter()
        warm_cards = group_home.assemble(store, time(), 0, home)
        warm_home_ms = (perf_counter() - started) * 1000
        assert warm_cards
        assert cards
        assert all(card['group_id'] in home['by_version'] for card in cards)
        radio = RadioCandidates(store, time(), initial_queue=True)
        try:
            targeted_started = perf_counter()
            for origin, nearby in adjacent.items():
                origin_key = definitions[origin]['key']
                with radio.prepared.planning_read():
                    connections = radio._group_connections(origin_key)
                    wanted = {definitions[other]['key']: likeness * support
                              for other, likeness, support in nearby
                              if definitions[other]['key'] in radio.modes}
                    assert connections == pytest.approx(wanted)
            targeted_ms = (perf_counter() - targeted_started) * 1000
            routes = []
            for origin in sorted(adjacent, key=lambda group: (-members[group], group))[:8]:
                prior = sorted(((right if left == origin else left, likeness, support)
                                for (left, right), (likeness, support) in strongest.items()
                                if origin in (left, right)), key=lambda row: (-row[1], -row[2], row[0]))
                routes.append({'origin': {'id': origin, **definitions[origin]},
                    'prior_max_song_edges': [describe(*row) for row in prior[:6]],
                    'current_group_routes': [describe(*row) for row in adjacent[origin][:6]],
                    'on_air_with_current_listening': radio._neighbours(definitions[origin]['key'])})
            report = {'library_recordings': len(maintained_library), 'song_crossings': len(rows),
                      'group_crossings': len(totals), 'adjacency_query_ms': query_ms,
                      'home_inputs_and_assembly_ms': home_ms,
                      'all_targeted_on_air_connections_ms': targeted_ms,
                      'warm_home_assembly_with_supported_routes_ms': warm_home_ms,
                      'home_cards': [{'group': card['group_id'], 'tracks': len(card['tracks'])} for card in cards],
                      'query_plan': plan, 'routes': routes}
            report_file('group-route-evidence.json').write_text(json.dumps(report, indent=2) + '\n')
            print(json.dumps(report, indent=2))
        finally:
            radio.close()
