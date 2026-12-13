"""Opt-in profiling of complete Apply on a disposable actual-library copy."""
import cProfile
import ast
from collections import Counter
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from functools import wraps
from threading import RLock
import hashlib
import json
from pathlib import Path
import pstats
import subprocess
import sys
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.schema.actual_library import copy_readonly_library
from tests.library_image.fixtures import report_file
from tests.radio_session_support import radio_controller, wait_for_preparation
from yt_playlist.composition.store import Store
from yt_playlist.composition import mode_composition
from yt_playlist.rec import measurement, musical_character, mode_rules as mode_surfaces
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.rec.radio_directions import RadioDirections
from yt_playlist.rec.stored_radio import PreparedRadio
from yt_playlist.controllers.recommendation_publications import RecommendationPublications
from yt_playlist.repos.radio_catalog import RadioCatalogRepo
from yt_playlist.web.radio_session import PlaylistRadio
from yt_playlist.web.routes import radio_session


@contextmanager
def _actual_controller(monkeypatch, store, now):
    """Keep real selection and saved queues beneath a silent extension.

    The shared app fixture controls the provider and periodic clock. Restore
    both candidate factories here so this opt-in profile never substitutes its
    deterministic catalog for the captured Library's musical evidence.
    """
    from yt_playlist.web import radio_recording_playback, radio_session as sessions

    # The library image mounts the source tree without installed package metadata.
    monkeypatch.setattr('yt_playlist.composition.updatecheck._raw_version', lambda: '0.0.0.dev0')
    with monkeypatch.context() as controlled, radio_controller(controlled, store, []) as state:
        controlled.setattr(sessions, 'RadioCandidates', RadioCandidates)
        controlled.setattr(radio_recording_playback, 'RadioCandidates', RadioCandidates)
        controller = state[0]
        controller.ctx.now_fn = lambda: now
        yield controller


def _prepared(controller):
    # This bounds a disposable profile run, not the user's response-time target.
    # It waits for app reader jobs and publications, never provider observations.
    wait_for_preparation(controller, timeout=150)


def _history(controller):
    return [tuple(track.get(field) for field in (
        'recording_id', 'key', 'video_id', 'radio_position', 'title', 'artist', 'duration', 'year'))
        for track in controller.status()['history']]


def _retained_state(controller):
    """Capture the exact current/explicitly selected prefix, including sources."""
    session = controller.session
    rows = controller.ctx.store.playlists.device_playlist(session.local_id)['entries']
    end = max(0, session.position)
    if session.selected_occurrence_id is not None:
        end = max(end, next(i for i, row in enumerate(rows) if row['id'] == session.selected_occurrence_id))
    sources = controller.recordings.entries(session, count=end + 1)
    return {'prefix': deepcopy(rows[:end + 1]), 'history': _history(controller),
        'position': session.position, 'furthest': session.furthest, 'transition': session.transition,
        'selected_occurrence_id': session.selected_occurrence_id,
        'sources': [{key: entry.get(key) for key in (
            'recordingId', 'recordingKey', 'playlistId', 'occurrenceId', 'source', 'videoId', 'localId')}
            for entry in sources]}


def _assert_retained(controller, before):
    after = _retained_state(controller)
    assert after == before, (before, after)


def _full_streams(controller):
    streams = controller.status()['directions']
    assert len(streams) == 4
    assert [len(branch['tracks']) for branch in streams] == [6] * 4
    assert len({branch['tracks'][0]['key'] for branch in streams}) == 4
    assert all(len({track['key'] for track in branch['tracks']}) == 6 for branch in streams)
    assert all(not branch['filling'] for branch in streams)
    return streams


def test_prepared_chill_fill_actual_library(request, tmp_path, monkeypatch):
    source = request.config.getoption('--schema-source-db')
    output = request.config.getoption('--radio-tuning-report')
    if not source or not output:
        pytest.skip('Supply --schema-source-db and --radio-tuning-report for this opt-in profile')
    report = {'python': sys.version, 'rank_reads': []}
    database = copy_readonly_library(Path(source).resolve(strict=True), tmp_path / 'radio-fill.db',
                                    monkeypatch, report)
    at = report.get('managed_library', {}).get('created_at', time.time())
    store = Store(database)
    candidates = None
    try:
        store.init_schema()

        mode_composition.scheduled(store, at)
        read_ranks = RadioCatalogRepo.tuning_ranks

        def timed_ranks(repo, *args, **kwargs):
            start = time.perf_counter()
            rows = read_ranks(repo, *args, **kwargs)
            report['rank_reads'].append({
                'seconds': time.perf_counter() - start, 'rows': len(rows),
                'includes_offers': kwargs.get('fresh_surface') is not None,
            })
            return rows

        monkeypatch.setattr(RadioCatalogRepo, 'tuning_ranks', timed_ranks)
        candidates = RadioCandidates(store, at)
        group = max(candidates.cluster_members, key=candidates.cluster_members.get)
        seed = candidates._initial_track_group_pool(group)[0]
        with _actual_controller(monkeypatch, store, at) as controller:
            result = controller.start(recording_key=seed['key'])
            assert result['ok'] and result['app_owned'], result
            _prepared(controller)
            entry, = result['entries']
            assert controller.rotate_recording(result['episode_id'], entry['occurrenceId'])['ok']
            _prepared(controller)
            before = _retained_state(controller)
            values = {**controller.session.candidates.tuning, 'energy': 0.}
            start = time.perf_counter()
            applied = controller.tune(values)
            report['apply_seconds'] = time.perf_counter() - start
            assert applied['ok'] and applied['tuning'] == values
            # Apply preserves useful previews. Independent reader jobs publish
            # complete streams; there is no synchronous head/fill handoff.
            start = time.perf_counter()
            _prepared(controller)
            report['fill_seconds'] = time.perf_counter() - start
            streams = _full_streams(controller)
            report['stream_lengths'] = [len(branch['tracks']) for branch in streams]
            report['directions'] = [[track['key'] for track in branch['tracks']] for branch in streams]
            _assert_retained(controller, before)
            assert controller.session.position == 0
            assert controller.persistence.load()['tuning'] == values
            assert controller.ctx.bridge.now_playing is None
            assert any(read['includes_offers'] and read['rows'] for read in report['rank_reads'])
    finally:
        if candidates is not None:
            candidates.close()
        store.conn.close()
        report_file(output).write_text(json.dumps(report, indent=2) + '\n')


def test_actual_library_tuning(request, tmp_path, monkeypatch):
    source = request.config.getoption('--schema-source-db')
    rotation = request.config.getoption('--radio-rotation-report')
    output = rotation or request.config.getoption('--radio-tuning-report')
    if not source or not output:
        pytest.skip('Supply --schema-source-db and --radio-tuning-report for this opt-in profile')
    report_path = report_file(output).resolve()
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report = {'python': sys.version, 'source': source, 'source_access': 'read-only copy',
              'provider': 'controlled in-memory transport; extension is silent', 'sources': {}}
    for name in ('rec/radio_candidates.py', 'rec/radio_rotation.py', 'rec/stored_radio.py',
                 'rec/radio_ranking.py', 'rec/radio_selection.py', 'rec/radio_streams.py',
                 'rec/radio_tuned.py', 'web/radio_queue.py',
                 'rec/radio_directions.py', 'repos/radio_catalog.py',
                 'repos/recommendation_publications.py', 'controllers/recommendation_publications.py',
                 'core/db_reads.py', 'composition/store.py',
                 'repos/listening_views.py', 'web/radio_listening.py',
                 'web/radio_session.py', 'web/radio_recording_playback.py', 'web/radio_direction_jobs.py',
                 'web/radio_persistence.py', 'web/radio_state.py', 'web/static/radio.js'):
        report['sources'][name] = hashlib.sha256((Path('src/yt_playlist') / name).read_bytes()).hexdigest()
    destination = tmp_path / 'radio-tuning.db'
    started = time.perf_counter()
    destination = copy_readonly_library(Path(source).resolve(strict=True), destination, monkeypatch, report)
    report['copy_seconds'] = time.perf_counter() - started
    store = Store(destination)
    # The managed baseline can predate bounded schema changes in the checkout.
    # Startup runs only against this disposable workspace, before timing Apply.
    store.init_schema()
    try:
        saved, _ = store.radio_checkpoints.load()
        report['checkpoint_sha256'] = hashlib.sha256(json.dumps(saved, sort_keys=True).encode()).hexdigest()
        report['dataset'] = {name: store.conn.execute('SELECT count(*) FROM ' + name).fetchone()[0]
                             for name in ('recordings', 'track_sources', 'play_events', 'listening_observations')}
        if rotation:
            _rotation(store, report, report_path, monkeypatch)
            report['phase'] = 'complete'
            return
        baseline = request.config.getoption('--radio-tuning-baseline')
        if baseline:
            report['baseline_revision'] = baseline
        captured_now = time.time()
        # Normalize any captured pre-cutover data through ordinary restoration
        # once, before the comparison. Every timed case then restores an app
        # checkpoint rather than repeatedly importing a native session.
        with _actual_controller(monkeypatch, store, captured_now) as controller:
            assert controller.join()['active'], 'Profile requires a saved ongoing Radio session'
            _prepared(controller)
            saved, _ = store.radio_checkpoints.load()
            assert saved and saved['app_owned'] and not saved['stopped']
        report['app_checkpoint_sha256'] = hashlib.sha256(json.dumps(saved, sort_keys=True).encode()).hexdigest()
        variants = ('baseline', 'optimized') if baseline else ('optimized',)
        representative = {'comfort': .17, 'theme': .5, 'energy': .31}
        cases = [('comfort_energy', representative)]
        if not baseline:
            cases.insert(0, ('restored', representative))
            changed = {'comfort': .17, 'theme': .9, 'energy': .31}
            for axes in (('comfort',), ('theme',), ('energy',), ('comfort', 'theme'),
                         ('theme', 'energy'), ('comfort', 'theme', 'energy')):
                cases.append(('_'.join(axes), {axis: value if axis in axes else .5
                                             for axis, value in changed.items()}))
            cases.extend([
                ('eclectic_full_on', {'comfort': .17, 'theme': 0., 'energy': 1.}),
                ('themed_chill', {'comfort': .17, 'theme': 1., 'energy': 0.}),
            ])
        for case, values, profiled in [(name, values, False) for name, values in cases] + [
                ('comfort_energy', representative, True)]:
            for variant in variants:
                # Restore the same controls/history, clock and random seed.
                # Apply owns replacement of the ordinary playlist's unplayed
                # tail; useful private publications may persist between cases.
                _, revision = store.radio_checkpoints.load()
                store.radio_checkpoints.save(json.dumps(saved), expected=revision)
                name = variant + ('_profile' if profiled else '')
                if not baseline and case != 'comfort_energy':
                    name += '_' + case
                report[name] = {'timings': {}, 'profiled': profiled}
                report['phase'] = name
                report_path.write_text(json.dumps(report, indent=2, default=str) + '\n')
                with monkeypatch.context() as measured:
                    if variant == 'baseline':
                        _baseline(measured, baseline, report)
                    _measure(store, report[name], measured,
                             report_path.with_name(report_path.stem + '-' + name + '.json'),
                             captured_now, values, profiled=profiled, warm=case != 'restored')
                if baseline and variant == 'optimized':
                    counterpart = 'baseline' + ('_profile' if profiled else '')
                    report[name]['matching_first_songs'] = sum(
                        old[0] == new[0] for old, new in zip(
                            report[counterpart]['directions'], report[name]['directions'], strict=True))
        report['phase'] = 'complete'
    finally:
        report_path.write_text(json.dumps(report, indent=2, default=str) + '\n')
        store.conn.close()


def _rotation(store, report, destination, monkeypatch):
    """Real catalog/prepared streams; controlled starts affect only this snapshot."""
    owned = store.rec_query.library_keys()
    heard = {row[0] for row in store.conn.execute('SELECT r.identity_key FROM recordings r WHERE '
        'EXISTS(SELECT 1 FROM play_events p WHERE p.recording_id=r.id) OR '
        'EXISTS(SELECT 1 FROM listening_observations o WHERE o.recording_id=r.id) UNION '
        "SELECT identity_key FROM rec_response_events WHERE kind='start'")}
    report['rotation_dataset'] = dict(owned=len(owned), unplayed_owned=len(owned - heard), heard=len(heard))
    report['provider'] = 'forbidden; starts and visible offers simulated in private snapshot'
    report['rotation_policy'] = 'Midpoint: equal familiar / unplayed library / unheard unowned, within musical eligibility'
    report['sessions'] = []
    now, all_picks = time.time(), set()
    work = Counter()
    score = RadioCandidates._score
    page = RecommendationPublications.candidate_page
    facts_owner = type(store.radio_catalog)
    facts = facts_owner.rotation_facts

    def counted_score(*args, **kwargs):
        work['scored'] += 1
        return score(*args, **kwargs)

    def counted_page(*args, **kwargs):
        result = page(*args, **kwargs)
        work['prepared_pages'] += 1
        work['prepared_rows'] += len(result['tracks'])
        return result

    def counted_facts(owner, keys):
        keys = list(keys)
        work['rotation_keys'] += len(keys)
        return facts(owner, keys)

    monkeypatch.setattr(RadioCandidates, '_score', counted_score)
    monkeypatch.setattr(RecommendationPublications, 'candidate_page', counted_page)
    monkeypatch.setattr(facts_owner, 'rotation_facts', counted_facts)

    def kind(track):
        return 'familiar' if track['key'] in heard else 'unplayed' if track['key'] in owned else 'new'

    def counts(tracks):
        return dict(Counter(kind(track) for track in tracks))

    for session, length in enumerate((120, 24, 24, 24)):
        current = {'session': session, 'picks': [], 'branches': [], 'timings': {}}
        report['sessions'].append(current)
        started = time.perf_counter()
        candidates = RadioCandidates(store, now + session * 3600)
        candidates.rng.seed(1212 + session)
        current['preparation'] = {'generation': candidates.generation,
            'complete_membership_modes': len(candidates.cluster_members),
            'initial_pool_counts': {mid: counts(pool) for mid, pool in candidates.pools.items()}}
        current['timings']['initialize'] = time.perf_counter() - started
        try:
            started = time.perf_counter()
            seeds = candidates.seed_offer()
            current['timings']['seed_offer'] = time.perf_counter() - started
            assert seeds
            current['seeds'] = counts(seeds)
            measurement.record_recommendations(store, 'radio_seed', seeds, now + session * 3600,
                request_id=f'rotation-{session}-seeds', ranker='radio-seed')
            history = [seeds[0]]
            directions = RadioDirections(candidates, seeds[0])
            directions.update(history, [], 0)
            for branch in directions.slots:
                assert branch and len(branch['tracks']) == 6
                current['branches'].append({'counts': counts(branch['tracks']),
                    'anchor': kind(branch['tracks'][0]), 'keys': [t['key'] for t in branch['tracks']]})
            measurement.record_recommendations(store, 'radio_directions',
                [track for branch in directions.slots for track in branch['tracks']], now + session * 3600,
                request_id=f'rotation-{session}-menu', ranker='radio-session')
            for position in range(length):
                before = work.copy()
                started = time.perf_counter()
                with candidates.prepared.planning_read():
                    track = candidates.next_track(history)
                elapsed = time.perf_counter() - started
                assert track and track['key'] not in {t['key'] for t in history}
                expected = kind(track)
                assert track['_radio_rotation'] == expected
                current['picks'].append(dict(key=track['key'], kind=expected,
                    repeated=track['key'] in all_picks, seconds=elapsed, work=dict(work - before)))
                history.append(track)
                all_picks.add(track['key'])
                store.rec_ledger.record_recommendation_outcomes(f'rotation-{session}-{position}', 'start',
                    [track['key']], now + session * 3600 + position, generated=True)
                heard.add(track['key'])
            current['counts'] = dict(Counter(pick['kind'] for pick in current['picks']))
            current['minimum_24_pick_counts'] = {
                category: min(sum(pick['kind'] == category for pick in current['picks'][offset:offset + 24])
                              for offset in range(length - 23))
                for category in ('familiar', 'unplayed', 'new')}
            current['repeated'] = sum(pick['repeated'] for pick in current['picks'])
            current['timings']['max_pick'] = max(pick['seconds'] for pick in current['picks'])
            current['max_work_per_pick'] = {metric: max(pick['work'].get(metric, 0) for pick in current['picks'])
                                          for metric in work}
            destination.write_text(json.dumps(report, indent=2, default=str) + '\n')
        finally:
            candidates.close()
    report['total_counts'] = dict(sum((Counter(session['counts']) for session in report['sessions']), Counter()))
    report['distinct_picks'] = len(all_picks)
    for session in report['sessions']:
        length = len(session['picks'])
        assert all(.27 * length <= session['counts'].get(kind, 0) <= .4 * length
                   for kind in ('familiar', 'unplayed', 'new')), session['counts']
        assert min(session['minimum_24_pick_counts'].values()) >= 4, session['minimum_24_pick_counts']
        assert session['max_work_per_pick']['scored'] <= 4 * 96
    _launch_rotation(store, report, monkeypatch, now + 4 * 3600)


def _launch_rotation(store, report, monkeypatch, now):
    """Exercise saved occurrence rotation; listening inputs remain independent."""
    evidence = report['launch'] = {'issued': [], 'branches': {}}
    with _actual_controller(monkeypatch, store, now) as c:
        issued = set()

        def saved_queue():
            saved = store.playlists.device_playlist(c.session.local_id)['entries']
            assert [row['identity_key'] for row in saved] == [track['key'] for track in c.session.tracks]
            facts = store.radio_catalog.rotation_facts(row['identity_key'] for row in saved if row['id'] not in issued)
            for row, track in zip(saved, c.session.tracks, strict=True):
                if row['id'] in issued:
                    continue
                fact = facts[row['identity_key']]
                expected = 'familiar' if fact['heard'] else 'unplayed' if fact['owned'] else 'new'
                assert track['_radio_rotation_slot'] == expected
                issued.add(row['id'])
                evidence['issued'].append({'key': row['identity_key'], 'kind': expected,
                    'occurrence_id': row['id'], 'recording_id': row['recording_id']})
            return deepcopy(saved)

        result = c.start()
        assert result['ok'] and result['app_owned'], result
        _prepared(c)
        for position in range(7):
            before = saved_queue()
            entry, = c.recordings.entries(c.session, position=position, count=1)
            # Explicit input for the musical-history experiment. App queue
            # rotation itself must never fabricate listening evidence.
            store.rec_ledger.record_recommendation_outcomes(
                f"launch:{entry['occurrenceId']}", 'start', [entry['recordingKey']], now, generated=True)
            assert c.rotate_recording(c.session.episode_id, entry['occurrenceId'])['ok']
            _prepared(c)
            after = saved_queue()
            assert after[:len(before)] == before
            assert len(c.session.heard) == position + 1
        evidence['saved'] = saved_queue()
        state = c.persistence.load()
        evidence['history'] = [{'key': t['key'], 'kind': t.get('_radio_rotation_slot')} for t in state['heard']]
        assert c.ctx.bridge.now_playing is None
        c.work.command(c.stop_workers)
        c.session.stop.set()
        assert c.work.wait(5)
        restored = PlaylistRadio(c.ctx)
        try:
            assert restored.join()['active']
            _prepared(restored)
            for legacy, theme in ((False, .51), (True, .52)):
                if legacy:
                    # Older saved musical metadata lacks the issued-category
                    # annotation. This is a data-upgrade case, not a native
                    # playback path or provider acknowledgement.
                    for tracks in (restored.session.tracks, restored.session.heard):
                        for track in tracks[:3]:
                            track.pop('_radio_rotation_slot', None)
                            track['_radio_rotation'] = 'familiar'
                before = _retained_state(restored)
                result = restored.tune({**restored.session.candidates.tuning, 'theme': theme})
                assert result['ok'], result
                _prepared(restored)
                _assert_retained(restored, before)
                branches = []
                for branch in _full_streams(restored):
                    facts = store.radio_catalog.rotation_facts(t['key'] for t in branch['tracks'])
                    counts = Counter('familiar' if facts[t['key']]['heard'] else
                                     'unplayed' if facts[t['key']]['owned'] else 'new' for t in branch['tracks'])
                    branches.append(dict(counts))
                    evidence['branches']['legacy' if legacy else 'preserved'] = branches
                    assert all(counts[kind] >= 1 for kind in ('familiar', 'unplayed', 'new')), counts
        finally:
            restored.work.command(restored.stop_workers)


def _baseline(monkeypatch, revision, report):
    """Compare original planning algorithms, with the same unbounded worker.

    Keep the corrected controller and reader lifetime in both measurements so
    both complete the requested operation instead of comparing an aborted plan
    with a complete one. No source file or checkout is modified.
    """
    from yt_playlist.rec import radio_candidates, stored_radio
    from yt_playlist.repos import recommendation_publications
    for module, owner, methods in (
        (radio_candidates, RadioCandidates, ('_stored_intensity_candidates', 'retain', '_energy')),
        (stored_radio, PreparedRadio, ('tracks', 'intensity_pool')),
    ):
        path = Path(module.__file__).relative_to(Path.cwd()).as_posix()
        source = subprocess.run(['git', 'show', revision + ':' + path], check=True, capture_output=True, text=True).stdout
        report.setdefault('baseline_sources', {})[path] = hashlib.sha256(source.encode()).hexdigest()
        node = next(node for node in ast.parse(source).body if isinstance(node, ast.ClassDef) and node.name == owner.__name__)
        namespace = dict(vars(module))
        for method in methods:
            definition = next(child for child in node.body if isinstance(child, ast.FunctionDef) and child.name == method)
            exec(compile(ast.Module(body=[definition], type_ignores=[]), f'{revision}:{path}', 'exec'), namespace)
            original = namespace[method]
            if method == '_stored_intensity_candidates' and 'heads' not in (original.__kwdefaults__ or {}):
                def legacy_intensity(self, *args, heads=False, original=original):
                    return original(self, *args)
                original = legacy_intensity
            monkeypatch.setattr(owner, method, original)

    # The baseline hydration method now belongs to the controller. Its pure
    # projection still accepts the same captured pages and catalog facts.
    path = 'src/yt_playlist/repos/recommendation_publications.py'
    source = subprocess.run(['git', 'show', revision + ':' + path], check=True, capture_output=True, text=True).stdout
    report.setdefault('baseline_sources', {})[path] = hashlib.sha256(source.encode()).hexdigest()
    owner = next(node for node in ast.parse(source).body if isinstance(node, ast.ClassDef)
                 and node.name == 'RecommendationPublicationsRepo')
    method = next(node for node in owner.body if isinstance(node, ast.FunctionDef) and node.name == '_hydrate_pages')
    namespace = dict(vars(recommendation_publications))
    exec(compile(ast.Module(body=[method], type_ignores=[]), f'{revision}:{path}', 'exec'), namespace)
    monkeypatch.setattr(RecommendationPublications, '_hydrate_pages', namespace['_hydrate_pages'])


def _measure(store, report, monkeypatch, report_path, captured_now, values, *, profiled, warm):
    try:
        saved, _ = store.radio_checkpoints.load()
        assert saved and not saved['stopped'], 'Profile requires a saved ongoing Radio session'
        with _actual_controller(monkeypatch, store, captured_now) as controller:
            assert controller.join()['active']
            if warm:
                _prepared(controller)
                controller.work.start_worker(
                    lambda: controller.session.candidates.planning_model().rng.seed(1105),
                    worker='radio_tuning').result()
            report['model_ready_at_apply'] = controller.session.candidates.model_ready
            before = _retained_state(controller)
            timing_lock = RLock()

            def timed(name, operation):
                @wraps(operation)
                def call(*args, **kwargs):
                    wall, cpu = time.perf_counter(), time.thread_time()
                    try:
                        return operation(*args, **kwargs)
                    finally:
                        with timing_lock:
                            timings = report['timings'].setdefault(name, dict(calls=0, wall_s=0., cpu_s=0.))
                            timings['calls'] += 1
                            timings['wall_s'] += time.perf_counter() - wall
                            timings['cpu_s'] += time.thread_time() - cpu
                return call

            for owner, name in ((RadioCandidates, '__init__'), (RadioCandidates, '_stored_intensity_candidates'),
                                (RadioCandidates, '_score'), (RadioCandidates, '_energy'), (RadioCandidates, '_genre_modes'),
                                (RadioCandidates, 'refresh_exclusions'), (PreparedRadio, 'intensity_pool'),
                                (RecommendationPublications, 'candidate_pages'),
                                (RecommendationPublications, '_hydrate_pages'), (musical_character, 'load')):
                monkeypatch.setattr(owner, name, timed(owner.__name__ + '.' + name, getattr(owner, name)))
            initialize = RadioCandidates.__init__

            def seeded(self, *args, **kwargs):
                initialize(self, *args, **kwargs)
                self.rng.seed(1105)

            monkeypatch.setattr(RadioCandidates, '__init__', seeded)
            app = FastAPI()
            app.include_router(radio_session.build(controller.ctx))
            profile = cProfile.Profile()
            with TestClient(app) as client:
                # cProfile observes this Apply worker. Timed collaborators
                # above also account for the independent stream readers.
                report['profile_scope'] = 'Apply worker; independent stream work counted separately'
                tune = controller.tune

                def measure_tune(*args, **kwargs):
                    wall, cpu = time.perf_counter(), time.thread_time()
                    try:
                        with profile if profiled else nullcontext():
                            return tune(*args, **kwargs)
                    finally:
                        report['worker_seconds'] = time.perf_counter() - wall
                        report['worker_cpu_seconds'] = time.thread_time() - cpu

                monkeypatch.setattr(controller, 'tune', measure_tune)
                started = time.perf_counter()
                response = client.post('/radio/tune', json=values)
                report['apply_seconds'] = time.perf_counter() - started
                report['http_status'] = response.status_code
                result = response.json()
                report['result'] = result
                assert response.status_code == 200 and result['ok'], result
                assert result['tuning'] == values
                with timing_lock:
                    report['apply_work'] = deepcopy(report['timings'])
                _assert_retained(controller, before)
                started = time.perf_counter()
                _prepared(controller)
                report['fill_seconds'] = time.perf_counter() - started

            final = controller.status()
            streams = _full_streams(controller)
            report['saved_tuning'] = store.radio_checkpoints.load()[0]['tuning']
            report['mode_count'] = len(controller.session.candidates.pools)
            report['history_unchanged'] = _history(controller) == before['history']
            report['retained_queue_unchanged'] = _retained_state(controller) == before
            # Canonical keys keep local songs and alternate YouTube sources in
            # the same musical comparison. Source identity is checked above on
            # the saved occurrences that must survive Apply.
            report['directions'] = [[track['key'] for track in branch['tracks']] for branch in streams]
            report['final_result'] = final
            assert final['tuning'] == report['saved_tuning'] == values
            assert report['history_unchanged'] and report['retained_queue_unchanged']
            assert controller.ctx.bridge.now_playing is None
            if profiled:
                profile.dump_stats(str(report_path.with_suffix('.pstats')))
                stats = pstats.Stats(profile)
                report['profile_top'] = [{'file': key[0], 'line': key[1], 'function': key[2],
                                         'calls': value[1], 'own_seconds': value[2], 'cumulative_seconds': value[3]}
                                        for key, value in sorted(stats.stats.items(), key=lambda item: item[1][3], reverse=True)[:35]]
    finally:
        report_path.write_text(json.dumps(report, indent=2, default=str) + '\n')
