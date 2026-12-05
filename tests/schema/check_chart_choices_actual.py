"""Build Charts choices from an isolated copy of the installed library."""
from contextlib import closing
from collections import Counter
import hashlib
import json
from pathlib import Path
import platform
import socket
import time

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.rec import listening_analytics, listening_editions, listening_insights
from yt_playlist.web.app import create_app


def test_chart_choices_actual_library(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setenv('YT_PLAYLIST_LISTENING_CHARTS', '1')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = time.time()
        payload = listening_analytics.build(store, now)
        assert payload is not None
        rows = [dict(zip(payload['columns'], values)) for values in payload['rows']]
        totals = {kind: sum(row[kind] for row in rows) for kind in ('hearts', 'skulls', 'clears', 'skips')}
        with store.read_snapshot() as snapshot:
            source = snapshot.store
            actions = [row for batch in source.listening_analytics.rating_actions(now) for row in batch
                       if row['identity_key'] in payload['catalog']]
        counts = Counter(row['status'] for row in actions)
        assert totals['hearts'] == counts['LIKE']
        assert totals['skulls'] == counts['DISLIKE']
        # Independently select the latest action of each account/recording.
        latest = {}
        for action in actions:
            key = (action['account_id'], action['identity_key'])
            previous = latest.get(key)
            if previous is None or (action['at'], action['id']) > (previous['at'], previous['id']):
                latest[key] = action
        lasting = [row for row in latest.values() if row['status'] == 'INDIFFERENT'
                   and not (row['current_status'] in ('LIKE', 'DISLIKE')
                            and row['at'] <= row['current_at'] <= now)]
        assert totals['clears'] == len(lasting)
        choices = next((story for story in listening_insights.candidates(payload)
                        if story['family'] == 'rating_actions'), None)
        if choices:
            for kind, total in choices['rating_counts'].items():
                assert sum(row[kind] for row in choices['rating_tracks']) + choices['rating_other_counts'][kind] == total
                assert sum(row[kind] for row in choices['rating_days']) == total
        report.update(recordings=len(payload['catalog']), raw_rating_actions=len(actions),
                      raw_unrates=counts['INDIFFERENT'], chart_totals=totals,
                      choices=choices, built_at=now)
        report_file('chart-choices.json').write_text(json.dumps(report, indent=2) + '\n')


@pytest.mark.browser
def test_chart_choices_actual_library_table(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setenv('YT_PLAYLIST_LISTENING_CHARTS', '1')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        payload = listening_analytics.build(store, time.time())
        story = next(item for item in listening_insights.candidates(payload) if item['family'] == 'rating_actions')
        edition = store.listening_analytics.prepared('listening_edition')
        # Use real library counts and names in the narrower support position.
        # Only placement is controlled; the source evidence is unchanged.
        others = [item for item in edition['stories'] if item['family'] != 'rating_actions']
        assert len(others) >= 2
        edition = listening_editions.present({**edition, 'stories': [*others[:2], story]})
        store.listening_analytics.publish(json.dumps(edition), time.time(), surface='listening_edition')
        app = create_app(store, lambda: {}, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1100})
                page.goto(f'http://127.0.0.1:{port}/charts')
                panel = page.locator('.le-rating_actions')
                expect(panel.locator('.le-evidence')).to_have_text(story['evidence'])
                expect(panel.locator('thead th')).to_have_text(['Song', 'Artist', 'Date', 'Ratings / skips'])
                expect(panel.locator('tbody tr')).to_have_count(7)
                page.evaluate('document.fonts.ready')
                assert panel.evaluate('el => el.scrollWidth <= el.clientWidth')
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                panel.screenshot(path=report_file('chart-choices-support.png'), animations='disabled')


@pytest.mark.browser
def test_home_discovery_counts_actual_library(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setenv('YT_PLAYLIST_LISTENING_CHARTS', '1')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        assert listening_analytics.build(store, time.time())
        edition = store.listening_analytics.prepared('listening_edition')
        story = next(item for item in edition['stories'] if item['family'] == 'discovery')
        counts = {key: sum(day[key] for day in story['discovery_days']) for key in ('new_tracks', 'new_artists')}
        assert story['title'] == f'{counts["new_tracks"]:,} songs. {counts["new_artists"]:,} artists.'
        print('FIRST_APPEARANCES', json.dumps({'counts': counts, 'days': story['discovery_days']}))
        app = create_app(store, lambda: {}, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1100})
                page.goto(f'http://127.0.0.1:{port}/charts')
                panel = page.locator('.le-discovery')
                expect(panel.get_by_role('heading')).to_have_text(story['title'])
                expect(panel.locator('.le-count-day')).to_have_count(28)
                expect(panel.locator('.le-format-key > span')).to_have_text([f'Songs {counts["new_tracks"]}', f'Artists {counts["new_artists"]}'])
                assert not any('%' in text for text in panel.locator('.le-svg-count').all_text_contents())
                point = panel.locator('.le-count-day').filter(has=page.locator('.le-count-bar:not([height="0"])')).last
                details = point.get_attribute('aria-label')
                point.hover()
                expect(page.locator('[role="tooltip"]:visible')).to_have_text(details)
                point.focus()
                expect(page.locator('[role="tooltip"]:visible')).to_have_text(details)
                for width in (1440, 1024, 1920):
                    page.set_viewport_size({'width': width, 'height': 1100})
                    page.evaluate('document.fonts.ready')
                    assert panel.evaluate('el => Math.abs(el.getBoundingClientRect().width - el.parentElement.getBoundingClientRect().width) < 1')
                    assert panel.locator('svg').bounding_box()['height'] < 350
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    page.screenshot(path=report_file(f'home-discovery-full-{width}.png'), full_page=True)
                    panel.screenshot(path=report_file(f'home-discovery-{width}.png'))


@pytest.mark.browser
def test_first_recorded_listens_actual_library(page, monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setenv('YT_PLAYLIST_LISTENING_CHARTS', '1')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        payload = listening_analytics.build(store, time.time())
        rows = [dict(zip(payload['columns'], values)) for values in payload['rows']]
        from datetime import date, timedelta
        from yt_playlist.rec.listening_dates import day
        since = (date.fromisoformat(payload['today']) - timedelta(days=29)).isoformat()
        # Independently join retained source provenance to each recording's
        # earliest exact listen. Current Discovery/Library flags are irrelevant.
        sources = dict(store.conn.execute('SELECT r.identity_key,MIN(s.first_found_at) '
            'FROM discovery_sources s JOIN discovery_origins o ON o.id=s.origin_id '
            'JOIN recordings r ON r.id=s.recording_id '
            "WHERE o.kind NOT IN ('spotify_export','takeout_export') GROUP BY r.id"))
        generated_at = min(at for at in sources.values() if at <= payload['built_at'])
        discovery_start = day(generated_at, payload['timezone'])
        assert payload['discovery_start'] == discovery_start
        assert store.listening_analytics.prepared()['discovery_start'] == discovery_start
        plays = [dict(row) for row in store.conn.execute('SELECT identity_key,played_at '
            'FROM play_event_subjects WHERE played_at<=? ORDER BY played_at,id', (payload['built_at'],))]
        with store.read_snapshot() as snapshot:
            observations = [row for batch in snapshot.store.listening_analytics.observations(payload['built_at'])
                            for row in batch]
        previous = {}
        for observation in observations:
            key = observation['identity_key']
            previous[key] = min(previous.get(key, observation['day']), observation['day'])
        first = {}
        for play in plays:
            first.setdefault(play['identity_key'], play['played_at'])
        introduced = {key: day(at, payload['timezone']) for key, at in first.items()
                      if sources.get(key) is not None and sources[key] <= at
                      and day(at, payload['timezone']) < previous.get(key, '9999-12-31')}
        measured = {row['track']: row['day'] for row in rows if row['discovery_tracks']}
        assert measured == introduced
        counts = {key: sum(row[field] for row in rows if since <= row['day'] <= payload['today'])
                  for key, field in (('new_tracks', 'discovery_tracks'), ('new_artists', 'discovery_artists'))}
        report.update(since=since, until=payload['today'], counts=counts,
                      discovery_start=discovery_start,
                      sourced_recordings=len(sources), introductions=len(introduced), windows={})
        app = create_app(store, lambda: {}, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1100})
                page.goto(f'http://127.0.0.1:{port}/playlists')
                report['runtime'] = {
                    'python': platform.python_version(),
                    'chromium': page.context.browser.version,
                    'build': updatecheck._raw_version(),
                    'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
                    'entry_point': 'Playlists > Charts > Listening analytics',
                    'assets': {},
                }
                navigation = page.get_by_role('navigation', name='Main navigation')
                chart_link = navigation.get_by_role('link', name='Charts', exact=True)
                if not chart_link.is_visible():
                    navigation.get_by_role('button', name='Navigation menu').click()
                expect(chart_link).to_be_visible()
                chart_link.click()
                page.get_by_role('button', name='Listening analytics', exact=True).click()
                page.get_by_role('group', name='Listening history window', exact=True).get_by_role(
                    'button', name='30d', exact=True).click()
                page.get_by_label('Time grouping', exact=True).select_option('day')
                page.wait_for_function("() => { const c=Alpine.$data(document.querySelector('[data-listening-analytics]')); return !c.busy && c.window === '30d' && c.period === 'day'; }")
                panel = page.get_by_role('region', name='Discovery listening', exact=True)
                expect(panel).to_be_visible()
                for filename in ('listening-analytics.js', 'listening-analytics-worker.js'):
                    response = page.request.get(f'http://127.0.0.1:{port}/static/{filename}')
                    assert response.status == 200
                    source = Path('src/yt_playlist/web/static') / filename
                    served_digest = hashlib.sha256(response.body()).hexdigest()
                    assert served_digest == hashlib.sha256(source.read_bytes()).hexdigest()
                    report['runtime']['assets'][filename] = served_digest
                expect(panel.locator('.lp-strip-label > span')).to_have_text([
                    'New songs heard', 'New artists heard'])
                expect(panel.locator('.lp-strip-label > strong')).to_have_count(0)
                totals = panel.evaluate('el => Alpine.$data(el).result.discovery.total')
                assert panel.evaluate('el => Alpine.$data(el).result.discovery.start') == max(since, discovery_start)
                assert {key: totals[key] for key in counts} == counts
                expect(panel.locator('.lp-cohort h4')).to_have_text('Repeat listens to Discovery songs')
                cohorts = panel.evaluate('el => Alpine.$data(el).result.cohorts')
                assert cohorts['introduced'] == counts['new_tracks']
                def verify_grid(grid, start):
                    eligible = {key: first_day for key, first_day in introduced.items()
                                if not start or first_day >= start}
                    assert grid['introduced'] == len(eligible)
                    # Recount raw exact replays independently, including same-day
                    # repeats, without using the prepared cohort metadata.
                    for i, column in enumerate(grid['columns']):
                        observed = {key: first_day for key, first_day in eligible.items()
                                    if (date.fromisoformat(payload['today'])-date.fromisoformat(first_day)).days >= column['end']}
                        repeat_counts = Counter()
                        for play in plays:
                            key, at = play['identity_key'], play['played_at']
                            if key in observed and at != first[key]:
                                age = (date.fromisoformat(day(at, payload['timezone']))-date.fromisoformat(observed[key])).days
                                if age <= column['end']:
                                    repeat_counts[key] += 1
                        assert column['observed'] == len(observed)
                        assert sum(row['cells'][i] for row in grid['rows']) == len(observed)
                        for row in grid['rows']:
                            assert row['cells'][i] == sum(row['start'] <= repeat_counts[key]
                                and (row['end'] is None or repeat_counts[key] <= row['end']) for key in observed)
                verify_grid(cohorts, since)
                report['windows']['30d'] = cohorts
                expect(panel.locator('.lp-cohort table, .lp-cohort p, .lp-cohort-key, .lp-cohort-bar')).to_have_count(0)
                expect(panel.locator('.lp-new-recent, .section-note, .lp-caption')).to_have_count(0)
                assert not any('%' in text for text in panel.locator('text, .lp-strip-label').all_text_contents())
                plot = panel.locator('.lp-new-tracks svg')
                expect(panel.locator('.lp-discovery-dot:visible')).to_have_count(0)
                box = plot.bounding_box()
                plot.hover(position={'x': box['width']-1, 'y': box['height']/2})
                expected_detail = panel.evaluate('''el => {
                    const c=Alpine.$data(el), last=c.result.discovery.series.at(-1);
                    return [c.dateLabel(last.day),
                        `${last.plays ? c.count(last.new_tracks) : '—'} new song${last.plays && last.new_tracks === 1 ? '' : 's'}`,
                        `${last.artist_plays ? c.count(last.new_artists) : '—'} new artist${last.artist_plays && last.new_artists === 1 ? '' : 's'}`].join(' · ');
                }''')
                expect(panel.locator('.lp-discovery-readout')).to_have_text(expected_detail)
                page.mouse.move(0, 0)
                expect(panel.locator('.lp-discovery-readout')).to_be_empty()
                plot.focus()
                expect(panel.locator('.lp-discovery-readout')).to_have_text(expected_detail)
                assert panel.locator('.lp-discovery-cursor').evaluate_all(
                    'els => els.length === 2 && els.every(el => el.getAttribute("x1") === "600")')
                panel.screenshot(path=report_file('first-listens-inspection.png'))
                report['inspection'] = expected_detail
                page.get_by_label('Time grouping', exact=True).focus()
                page.mouse.move(0, 0)
                for width in (1440, 1024, 1920):
                    page.set_viewport_size({'width': width, 'height': 1100})
                    page.evaluate('document.fonts.ready')
                    assert panel.locator('.lp-discovery-chart > svg').evaluate_all(
                        'els => els.length === 2 && els.every(el => el.getBoundingClientRect().height === 150)')
                    assert panel.evaluate('el => Math.abs(el.getBoundingClientRect().width - el.parentElement.getBoundingClientRect().width) < 1')
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
                    page.wait_for_function('window.scrollY === 0')
                    page.screenshot(path=report_file(f'first-listens-page-{width}.png'), full_page=True)
                    panel.screenshot(path=report_file(f'first-listens-{width}.png'))
                page.get_by_role('group', name='Listening history window', exact=True).get_by_role('button', name='All time', exact=True).click()
                page.wait_for_function("() => { const c=Alpine.$data(document.querySelector('[data-listening-analytics]')); return !c.busy && c.window === 'all'; }")
                all_cohorts = panel.evaluate('el => Alpine.$data(el).result.cohorts')
                timeline = panel.evaluate('el => Alpine.$data(el).result.discovery')
                assert timeline['start'] == discovery_start
                assert timeline['series'][0]['day'] == discovery_start
                assert timeline['series'][-1]['day'] == payload['today']
                report['all_time_discovery'] = {key: timeline[key] for key in ('start', 'period')}
                verify_grid(all_cohorts, None)
                report['windows']['all'] = all_cohorts
                for width in (1440, 1024):
                    page.set_viewport_size({'width': width, 'height': 1100})
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
                    page.wait_for_function('window.scrollY === 0')
                    page.screenshot(path=report_file(f'discovery-all-page-{width}.png'), full_page=True)
                    panel.screenshot(path=report_file(f'discovery-all-{width}.png'))
                    panel.locator('.lp-cohort').screenshot(path=report_file(f'returns-all-{width}.png'))
                report_file('discovery-repeat-grid.json').write_text(json.dumps(report, indent=2) + '\n')
