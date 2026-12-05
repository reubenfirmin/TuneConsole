"""Reconcile Flott Flyt's story with its actual dated listening and rating evidence."""
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
import socket

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core.store import Store
from yt_playlist.rec import listening_analytics, listening_insights
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_flott_flyt_marks_the_listens_that_preceded_its_heart(page, monkeypatch):
    report = {'provider': 'No external clients or playback; actual saved listening and rating evidence.'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setenv('YT_PLAYLIST_LISTENING_CHARTS', '1')
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    now = datetime(2026, 12, 4, 19, 44, tzinfo=timezone.utc).timestamp()
    with closing((store := Store(path)).conn):
        store.init_schema()
        with store.read_snapshot() as snapshot:
            payload = listening_analytics.calculate(snapshot.store, now)
        stories = [story for story in listening_insights.candidates(payload)
                   if story['family'] == 'slow_heart' and story['timeline'][0]['name'] == 'Flott Flyt']
        assert len(stories) == 1
        story = stories[0]
        key = story['timeline'][0]['id']
        rows = [dict(zip(payload['columns'], row)) for row in payload['rows']]
        history = [row for row in rows if row['track'] == key]
        heart_day = max(row['day'] for row in history if row['hearts'])
        plays = Counter()
        for row in history:
            if row['plays'] and row['day'] <= heart_day:
                plays[row['day']] += row['plays']
        before = {day: count for day, count in plays.items() if day < heart_day}
        report.update(story=story, listening_days_before=before, heart_day=heart_day,
                      history=[{k: row[k] for k in ('day', 'plays', 'hearts', 'sightings')} for row in history])
        report_file('2037-flott-flyt-evidence.json').write_text(json.dumps(report, indent=2))
        assert story['since'] == min(before), report
        assert story['timeline'][0]['counts'] == dict(sorted(plays.items()))
        assert story['decision_day'] == heart_day
        assert f'{len(before)} days' in story['evidence']

        listening_analytics.build(store, now)
        edition = store.listening_analytics.prepared('listening_edition')
        # Retain the actual candidate's facts. Select this reported card in the
        # private edition if daily rotation currently chooses other subjects.
        report['selected_in_normal_edition'] = any(item['id'] == story['id'] for item in edition['stories'])
        if not report['selected_in_normal_edition']:
            edition['stories'] = [story]
            store.listening_analytics.publish(json.dumps(edition), now, surface='listening_edition')
        report['edition_story_ids'] = [item['id'] for item in edition['stories']]
        app = create_app(store, dict, now_fn=lambda: now, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.set_viewport_size({'width': 1600, 'height': 1100})
                page.goto(f'http://127.0.0.1:{port}/playlists')
                page.get_by_role('link', name='Charts', exact=True).click()
                panel = page.locator('.le-decisions')
                expect(panel.get_by_role('heading')).to_have_text('Flott Flyt. A slowly earned heart.')
                expect(panel.locator('.le-evidence')).to_have_text(story['evidence'])
                expect(panel.locator('[data-listening-day]')).to_have_count(len(plays))
                expect(panel.locator('[data-decision-day]')).to_have_attribute('data-decision-day', heart_day)
                for day, count in before.items():
                    mark = panel.locator(f'[data-listening-day="{day}"]')
                    expect(mark).to_be_visible()
                    assert 60 < float(mark.get_attribute('cx')) < 660
                span = (datetime.fromisoformat(heart_day) - datetime.fromisoformat(min(before))).days + 1
                expected_positions = {}
                for day, count in plays.items():
                    elapsed = (datetime.fromisoformat(day) - datetime.fromisoformat(min(before))).days
                    expected_x = 60 + 600 * (elapsed + .5) / span
                    actual_x = float(panel.locator(f'[data-listening-day="{day}"]').get_attribute('cx'))
                    assert abs(actual_x - expected_x) < .000001
                    expected_positions[day] = {'expected': expected_x, 'actual': actual_x, 'plays': count}
                first = panel.locator(f'[data-listening-day="{min(before)}"]')
                first.focus()
                first_date = datetime.fromisoformat(min(before))
                play_label = 'play' if plays[min(before)] == 1 else 'plays'
                expect(page.get_by_role('tooltip')).to_have_text(
                    f'{first_date:%b} {first_date.day}, {first_date:%Y}: {plays[min(before)]} {play_label}')
                heart = panel.locator('[data-decision-day]')
                heart.focus()
                heart_date = datetime.fromisoformat(heart_day)
                expect(page.get_by_role('tooltip')).to_have_text(
                    f'{heart_date:%b} {heart_date.day}, {heart_date:%Y}: Heart')
                heart.evaluate('node => node.blur()')
                page.mouse.move(0, 0)
                expect(page.locator('#app-page')).to_have_css('opacity', '1')
                page.evaluate('document.fonts.ready')
                page.screenshot(path=report_file('2037-flott-flyt-story.png'), full_page=True)
                panel.screenshot(path=report_file('2037-flott-flyt-card.png'))
                report['asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
                report['chromium'] = page.context.browser.version
                report['rendered_listening_days'] = panel.locator('[data-listening-day]').evaluate_all(
                    'marks => marks.map(mark => ({day: mark.dataset.listeningDay, x: mark.getAttribute("cx")}))')
                report['independent_positions'] = expected_positions
                report['entry_point'] = 'Playlists, visible Charts navigation, default Home stories'
                report['page_errors'] = errors
                assert not errors
        report_file('2037-flott-flyt-evidence.json').write_text(json.dumps(report, indent=2))
