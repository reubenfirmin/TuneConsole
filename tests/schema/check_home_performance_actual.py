"""Measure the first and repeat rendered Home visit on a private Library snapshot."""

from collections import defaultdict
from contextlib import closing, contextmanager
import cProfile
from functools import wraps
import io
import json
import pstats
import socket
import threading
import time
from urllib.parse import parse_qs, urlsplit

import pytest
import uvicorn
from playwright.sync_api import expect
from fastapi.testclient import TestClient

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck, repair
from yt_playlist.core import migrations
from yt_playlist.core import db_revisions
from yt_playlist.core import db_reads
from yt_playlist.core import sqlite_database
from yt_playlist.core.store import Store
from yt_playlist.core.read_role import is_background_read
from yt_playlist.controllers import home_board
from yt_playlist.controllers.choice_context import ChoiceContexts
from yt_playlist.controllers.home_query import HomeQuery
from yt_playlist.rec import (account_growth, choice_capture, choice_evidence, fresh_pool, group_home, group_learning,
                             group_viz, home_cards, home_prepared, home_vibe,
                             into_recently, recurring_choices, stored_groups, taste_analysis, tv)
from yt_playlist.repos import catalog_artist_evidence, catalog_grooming, live_group_queries, recording_relationships
from yt_playlist.repos.artists import ArtistRepo
from yt_playlist.controllers.tracks import Tracks
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('requested', [None, 'directions'], ids=['landing', 'mixes'])
def test_actual_library_home_profile(monkeypatch, requested):
    """Attribute startup and foreground composition separately from browser timings."""
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    # Profiling adds substantial call overhead. Ordinary browser measurements
    # below retain the normal request budget and provide acceptance timings.
    monkeypatch.setattr(db_reads, 'READ_SECONDS', 60)
    report = {'profiling_read_budget_seconds': 60, 'requested': requested}

    def profile(name, operation):
        profiler = cProfile.Profile()
        try:
            return profiler.runcall(operation)
        finally:
            output = io.StringIO()
            pstats.Stats(profiler, stream=output).sort_stats('cumulative').print_stats(50)
            report[name] = output.getvalue()
            report_file('home-profile.json').write_text(json.dumps(report, indent=2) + '\n')

    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    original = HomeQuery.page
    visits = []

    def profiled_page(*args, **kwargs):
        visits.append(True)
        return profile(f'HomeQuery.page-{len(visits)}', lambda: original(*args, **kwargs))

    monkeypatch.setattr(HomeQuery, 'page', profiled_page)
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = profile('create_app', lambda: create_app(store, lambda: {}, background_work=False))
        with TestClient(app) as client:
            for _ in range(2):
                response = client.get('/' if requested is None else '/?panel=' + requested)
                assert response.status_code == 200
                assert 'id="home"' in response.text
                report['selected_panel'] = response.context['home_default_panel']
                if requested == 'directions':
                    assert 'gen-card-body' in response.text


def test_actual_library_version_policy_reads():
    """Retain the actual SQL plan and cost behind Home's version exclusion."""
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    report = {'reads': []}
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        report['relationships'] = [tuple(row) for row in store.conn.execute(
            'SELECT kind,status,count(*) FROM recording_relationships GROUP BY kind,status')]
        for _ in range(2):
            with store.read_view(pinned=True) as reader:
                statements = []
                reader.conn.set_trace_callback(statements.append)
                started, cpu = time.perf_counter(), time.thread_time()
                policy = reader.tracks.version_policy()
                elapsed, cpu = time.perf_counter() - started, time.thread_time() - cpu
                reader.conn.set_trace_callback(None)
                queries = [sql for sql in statements if sql.lstrip().upper().startswith(('SELECT', 'WITH'))]
                report['reads'].append({
                    'seconds': elapsed, 'thread_cpu_seconds': cpu,
                    'recordings': len(policy['confirmed_memberships']),
                    'membership_revision': policy['membership_revision'],
                    'queries': [{'sql': sql, 'plan': [tuple(row) for row in reader.conn.execute(
                        'EXPLAIN QUERY PLAN ' + sql)]} for sql in queries],
                })
                report_file('home-version-policy.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))


def test_actual_library_catalog_subject_reads():
    """Measure the catalog queries observed holding Home's revision lock."""
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    report = {}
    with closing(store.conn):
        store.init_schema()
        sources = [row[0] for row in store.conn.execute(
            "SELECT id FROM track_sources WHERE source_type='youtube' ORDER BY id LIMIT 200")]
        for name, operation in (
            ('work', lambda: store.tracks.next_catalog_work_subject(time.time())),
            ('source', lambda: store.tracks.next_catalog_source_subject(time.time(), retained_only=True)),
            ('artist', lambda: store.artists.next_groom_subject(time.time(), independent_only=True)),
            ('artist_repeat', lambda: store.artists.next_groom_subject(time.time(), independent_only=True)),
            ('credits', lambda: catalog_artist_evidence.source_credits(store.conn, sources)),
            ('groom', lambda: store.tracks.groom_catalog_batch(time.time())),
            ('groom_repeat', lambda: store.tracks.groom_catalog_batch(time.time())),
        ):
            statements = []
            store.conn.set_trace_callback(statements.append)
            started, cpu = time.perf_counter(), time.thread_time()
            result = operation()
            elapsed, cpu = time.perf_counter() - started, time.thread_time() - cpu
            store.conn.set_trace_callback(None)
            queries = [sql for sql in statements if sql.lstrip().upper().startswith(('SELECT', 'WITH'))]
            report[name] = {'seconds': elapsed, 'thread_cpu_seconds': cpu,
                'subject': result.get('id', result.get('artist_id', result.get('recording_id')))
                    if isinstance(result, dict) else None,
                'sample_sources': sources if name == 'credits' else None,
                'result_count': len(result) if isinstance(result, (dict, list)) else int(bool(result)),
                'queries': [{'sql': sql, 'plan': [tuple(row) for row in store.conn.execute(
                    'EXPLAIN QUERY PLAN ' + sql)]} for sql in queries]}
    report_file('home-catalog-subjects.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))


@pytest.mark.browser
@pytest.mark.parametrize('background_work', [False, True])
@pytest.mark.parametrize('entry', ['direct', 'navigation'])
def test_actual_library_home_first_and_repeat(page, monkeypatch, background_work, entry):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    phases = defaultdict(list)
    foreground = threading.local()
    queries = []
    admissions = []
    original_read_view = sqlite_database.read_view

    @contextmanager
    def read_view(source, *args, **kwargs):
        with original_read_view(source, *args, **kwargs) as reader:
            if not is_background_read():
                admissions.append({'pinned': kwargs.get('pinned'),
                    'activity_paused': source.activity_paused,
                    'evidence_maintenance': getattr(source, '_evidence_maintenance', 0),
                    'memo': getattr(getattr(reader, '_memoized_read', None), '__qualname__', None)})
            yield reader

    monkeypatch.setattr(sqlite_database, 'read_view', read_view)
    def timed(owner, name):
        original = getattr(owner, name)

        @wraps(original)
        def call(*args, **kwargs):
            capture = defaultdict(list) if owner is HomeQuery else getattr(foreground, 'phases', None)
            if owner is HomeQuery:
                foreground.phases = capture
            started, cpu = time.perf_counter(), time.thread_time()
            try:
                return original(*args, **kwargs)
            finally:
                elapsed = time.perf_counter() - started
                phase = f'{owner.__name__}.{name}'
                phases[phase].append(elapsed)
                if capture is not None:
                    capture[phase].append(elapsed)
                if owner is HomeQuery:
                    queries.append({'requested': kwargs.get('requested'), 'fragment': kwargs.get('fragment'),
                        'seconds': elapsed, 'thread_cpu_seconds': time.thread_time() - cpu,
                        'read_state': {'activity_paused': store.activity_paused,
                            'evidence_maintenance': getattr(store, '_evidence_maintenance', 0),
                            'recommendation_retirement': getattr(store, '_recommendation_retirement_pending', False)},
                        'phases': {key: {'calls': len(values), 'seconds': round(sum(values), 3)}
                                   for key, values in capture.items()}})
                    del foreground.phases

        monkeypatch.setattr(owner, name, call)

    for owner, names in (
        (Store, ('init_schema', '_bind_repositories')),
        (migrations, ('migrate',)),
        (repair, ('run_once',)),
        (db_revisions.Revisions, ('__init__',)),
        (sqlite_database, ('enable_wal',)),
        (home_board.HomeBoard, ('feed', 'query')),
        (HomeQuery, ('page',)),
        (account_growth, ('view',)),
        (home_prepared, ('collections', 'recap_notice', 'present_mix_choices', 'with_starter_fallback')),
        (choice_evidence, ('present', '_submit_offer', '_issue')),
        (ChoiceContexts, ('mix',)),
        (choice_capture.CaptureQueue, ('enqueue',)),
        (recurring_choices, ('local_context',)),
        (into_recently, ('load',)),
        (fresh_pool, ('pick',)),
        (tv, ('queue',)),
        (home_cards.HomeCards, ('cards', '_load_mix_batch', '_current_flat_batch', 'built_fresh', 'audit')),
        (home_cards, ('_group_cards', '_completion_catalog', '_complete_card')),
        (taste_analysis, ('library_summary',)),
        (group_viz, ('prepared', 'current_head')),
        (group_home, ('inputs', '_flat_inputs')),
        (group_home, ('assemble', '_assemble', '_choose_group')),
        (stored_groups.Selection, ('load_lanes', 'lane_eligibility', 'lane_groups')),
        (group_learning, ('mix_allocation',)),
        (home_vibe, ('ranker',)),
        (live_group_queries, ('definitions', 'adjacent_groups')),
        (recording_relationships, ('policy', '_group_memberships', 'compatible_album_track_groups')),
        (catalog_grooming, ('prepare_batch', 'groom_batch', '_groom_official_album_tracks',
                            '_unsupported_album_works', '_work_subject')),
        (ArtistRepo, ('track_artist_ids',)),
        (Tracks, ('associate_local_metadata',)),
    ):
        for name in names:
            timed(owner, name)

    started = time.perf_counter()
    store = Store(path)
    phases['Store.__init__'].append(time.perf_counter() - started)
    report = {'background_work': background_work, 'entry': entry, 'visits': [], 'tab_visits': [],
              'home_requests': [], 'queries': queries, 'read_admissions': admissions}
    report_name = f'home-1787-{entry}-{background_work}'
    with closing(store.conn):
        store.init_schema()
        # The captured baseline may need a one-time migration. Measure the
        # already-upgraded launch separately, matching an ordinary restart.
        reopened = Store(path)
        with closing(reopened.conn):
            started = time.perf_counter()
            reopened.init_schema()
            report['second_schema_seconds'] = time.perf_counter() - started
        started = time.perf_counter()
        app = create_app(store, lambda: {}, background_work=background_work)
        phases['create_app'].append(time.perf_counter() - started)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            started = time.perf_counter()
            with LiveServer(server, sockets=[sock]):
                report['server_ready_s'] = time.perf_counter() - started
                page.set_viewport_size({'width': 1440, 'height': 1000})

                def capture(path):
                    page.mouse.move(8, 8)
                    page.evaluate('async () => { await Promise.all(document.getAnimations()'
                        '.filter(animation => Number.isFinite(animation.effect.getComputedTiming().endTime))'
                        '.map(animation => animation.finished.catch(() => {}))); }')
                    page.screenshot(path=path, full_page=True)

                def home_response(response):
                    url = urlsplit(response.url)
                    if url.path == '/':
                        query = parse_qs(url.query)
                        report['home_requests'].append({
                            'url': response.url, 'status': response.status,
                            'panel': query.get('panel', [None])[0],
                            'fragment': query.get('fragment') == ['1'],
                            'resource_type': response.request.resource_type,
                            'request_timing': response.request.timing,
                        })

                page.on('response', home_response)
                for index in range(2):
                    if entry == 'navigation':
                        response = page.goto(f'http://127.0.0.1:{port}/playlists', timeout=90000)
                        assert response is not None and response.ok
                    previous = {name: len(values) for name, values in phases.items()}
                    started = time.perf_counter()
                    if entry == 'navigation':
                        with page.expect_response(lambda item: urlsplit(item.url).path == '/') as opened:
                            page.get_by_role('link', name='TuneConsole home', exact=True).click()
                        response = opened.value
                        expect(page.locator('#home')).to_be_visible(timeout=90000)
                        expect(page.get_by_role('tab', selected=True)).to_have_count(1)
                    else:
                        response = page.goto(f'http://127.0.0.1:{port}/?panel=directions&visit={index}#directions',
                                             timeout=90000)
                    report['visits'].append({
                        'seconds': time.perf_counter() - started,
                        'url': page.url,
                        'status': response.status if response is not None else None,
                        'phases': {name: {'calls': len(values) - previous.get(name, 0),
                                          'seconds': round(sum(values[previous.get(name, 0):]), 3)}
                                   for name, values in phases.items() if len(values) > previous.get(name, 0)},
                    })
                    # Keep phase evidence when the ordinary page fails, rather
                    # than losing the diagnostic at the status assertion.
                    report_file(f'{report_name}.json').write_text(json.dumps(report, indent=2) + '\n')
                    assert response is not None and response.ok
                    expect(page.get_by_role('tab', name='Mix tapes')).to_be_visible(timeout=90000)
                    expect(page.locator('.home-growth')).to_be_visible()
                    if entry == 'navigation':
                        report['visits'][-1]['selected_tab'] = page.get_by_role('tab', selected=True).inner_text()
                        if index == 1:
                            capture(report_file(f'{report_name}-landing.png'))
                        continue
                    cards = page.locator('.gen-card-body').evaluate_all(
                        '(nodes) => nodes.map(node => JSON.parse(node.dataset.tracks).length)')
                    assert len(cards) >= 2 and all(count >= 4 for count in cards), cards
                    report['visits'][-1]['rendered_card_tracks'] = cards
                    report['visits'][-1]['track_artwork'] = page.locator('.gen-card-body').evaluate_all(
                        '(nodes) => nodes.map(node => { const tracks = JSON.parse(node.dataset.tracks); '
                        'return {video: tracks.filter(track => !!track.video_id).length, '
                        'thumbnail: tracks.filter(track => !!track.thumbnail).length}; })')
                    if index == 0:
                        # The template removes images after CDN failures. Record
                        # track URLs separately so offline rendering is clear.
                        page.wait_for_function(
                            "() => [...document.querySelectorAll('.gen-poster img')].every(image => image.complete)",
                            timeout=15000)
                        report['visits'][-1]['artwork'] = page.locator('.gen-poster img').evaluate_all(
                            '(images) => ({remaining: images.length, loaded: images.filter(image => image.naturalWidth > 0).length})')
                        capture(report_file(f'{report_name}.png'))
                response = page.goto(f'http://127.0.0.1:{port}/playlists', timeout=90000)
                assert response is not None and response.ok
                started = time.perf_counter()
                page.get_by_role('link', name='TuneConsole home', exact=True).click()
                expect(page.locator('#home')).to_be_visible(timeout=90000)
                expect(page.get_by_role('tab', selected=True)).to_have_count(1)
                report['home_link_seconds'] = time.perf_counter() - started
                page.evaluate('window.originalDocument = document; '
                              'window.originalPlayer = document.querySelector(".global-now-playing")')
                # Exercise actual deferred tab requests as well as cached returns.
                # No playback controls are used by these navigation checks.
                for repeat in range(2):
                    for label, area, content in (
                        ('Long play', 'album-choices', '#home-album-choices'),
                        ('Mix tapes', 'directions', '.gen-card'),
                        ('On air', 'radio', '.radio-home'),
                    ):
                        tab = page.get_by_role('tab', name=label, exact=True)
                        expect(tab).to_be_visible()
                        previous = len(report['home_requests'])
                        started = time.perf_counter()
                        tab.click()
                        expect(tab).to_have_attribute('aria-selected', 'true', timeout=90000)
                        expect(page.locator(f'[data-dash="{area}"] {content}').first).to_be_visible(timeout=90000)
                        report['tab_visits'].append({
                            'label': label, 'repeat': repeat, 'seconds': time.perf_counter() - started,
                            'requests': report['home_requests'][previous:],
                        })
                        capture(report_file(f'{report_name}-{area}-{repeat}.png'))
                        report['tab_visits'][-1]['settled_capture_seconds'] = time.perf_counter() - started
                        report_file(f'{report_name}.json').write_text(json.dumps(report, indent=2) + '\n')
                assert page.evaluate('document === window.originalDocument && '
                                     'window.originalPlayer === document.querySelector(".global-now-playing")')
                assert all(request['status'] == 200 for request in report['home_requests']), report['home_requests']
        report['phases_total'] = {name: {'calls': len(values), 'seconds': round(sum(values), 3)}
                                  for name, values in phases.items()}
    report_file(f'{report_name}.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))
