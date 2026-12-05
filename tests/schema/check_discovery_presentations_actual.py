"""Check presentation persistence on a disposable managed actual-library snapshot."""
from contextlib import closing
import json
import socket
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from tests.test_discovery_presentations import presentation
from yt_playlist.core.store import Store


def private_store(evidence):
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    store = Store(path)
    store.init_schema()
    return store


def test_confirmed_play_records_only_the_exact_discovery_recording():
    evidence = {}
    store = private_store(evidence)
    with closing(store.conn):
        # Prefer the reported So Flute recording when using its retained dataset.
        recording = store.conn.execute('''SELECT r.id,r.identity_key,s.video_id FROM recordings r
            JOIN track_sources s ON s.id=r.discovery_entry_id
            WHERE r.discovery_first_shown IS NULL AND s.video_id IS NOT NULL
            ORDER BY r.id=7718 DESC,r.id LIMIT 1''').fetchone()
        assert recording is not None
        account = store.accounts.get_master_account()
        before = {row['id']: row['discovery_first_shown'] for row in store.conn.execute(
            'SELECT id,discovery_first_shown FROM recordings')}
        now = time.time()
        store.history.record_play_event(account.id, recording['identity_key'], recording['video_id'], now,
                                        browser_listen_id='actual-presentation-check')
        store.history.record_play_event(account.id, recording['identity_key'], recording['video_id'], now + 1,
                                        browser_listen_id='actual-presentation-check')
        after = {row['id']: row['discovery_first_shown'] for row in store.conn.execute(
            'SELECT id,discovery_first_shown FROM recordings')}
        changed = [key for key in after if before[key] != after[key]]
        assert changed == [recording['id']]
        assert presentation(store, recording['id']) == {
            'discovery_first_shown': now, 'discovery_last_shown': now, 'discovery_offered_count': 0}
        evidence.update(recording=dict(recording), presentation=presentation(store, recording['id']),
                        changed_recordings=changed)
    report_file('confirmed-play-presentation.json').write_text(json.dumps(evidence, indent=2) + '\n')


def test_pool_page_counts_exact_plays_including_generated_sessions(monkeypatch):
    from fastapi.testclient import TestClient
    from yt_playlist.core import updatecheck
    from yt_playlist.web.app import create_app

    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.24.dev0')
    evidence = {}
    store = private_store(evidence)
    with closing(store.conn):
        exact = {row['recording_id']: dict(row) for row in store.conn.execute('''
            SELECT recording_id,count(*) plays,sum(is_generated=1) generated
            FROM play_events WHERE recording_id IS NOT NULL GROUP BY recording_id''')}
        retained = {row['id']: json.loads(row['discovery_views']) for row in store.conn.execute(
            "SELECT id,discovery_views FROM recordings WHERE discovery_entry_id IS NOT NULL")}
        app = create_app(store, dict, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            response = client.get('/discovery')
            assert response.status_code == 200
            rows = response.context['tracks']
            assert rows
            for row in rows:
                recording = row['recording_id']
                assert row['plays'] == exact.get(recording, {}).get('plays', 0)
                assert row['offered_count'] == sum(not key.startswith('play:') for key in retained[recording])
            generated = [row for row in rows if exact.get(row['recording_id'], {}).get('generated', 0)]
            assert generated, 'The library must contain a Discovery recording played in a generated session'
            pictured = [row for row in rows if row['recording_id'] in
                        (15049, 16657, 16972, 17263, 9398, 15051, 16922, 17600)]
            evidence.update(pool_rows=len(rows), generated_played_recordings=len(generated),
                            pictured=[{field: row[field] for field in
                                       ('recording_id', 'title', 'plays', 'offered_count', 'first_shown')}
                                      for row in pictured])
    report_file('actual-pool-play-counts.json').write_text(json.dumps(evidence, indent=2) + '\n')


@pytest.mark.browser
def test_home_navigation_request_persists_a_visible_song(page, monkeypatch, caplog):
    from playwright.sync_api import expect
    import uvicorn

    from tests.live_server import LiveServer
    from yt_playlist.core import updatecheck
    from yt_playlist.web.app import create_app

    evidence = {}
    store = private_store(evidence)
    with closing(store.conn), caplog.at_level('INFO', logger='yt_playlist.controllers.discovery'):
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.24.dev0')
        app = create_app(store, dict, background_work=False)
        page.route('https://**', lambda route: route.abort())
        page.route('**/bridge/status', lambda route: route.fulfill(json={'connected': True}))
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.set_viewport_size({'width': 1440, 'height': 1000})
        page.clock.install()
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            server = uvicorn.Server(uvicorn.Config(app, port=sock.getsockname()[1], log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                base = f'http://127.0.0.1:{sock.getsockname()[1]}'
                page.goto(base + '/?panel=directions#directions')
                with page.expect_response('**/?panel=discover&fragment=1'):
                    page.get_by_role('tab', name='Discover', exact=True).click()
                    page.clock.run_for(50)
                tile = page.locator('#discovery-track-grid > [data-discovery-id]').first
                expect(tile).to_be_attached()
                key = tile.get_attribute('data-discovery-id')
                recording = store.conn.execute('SELECT id FROM recordings WHERE identity_key=?', (key,)).fetchone()[0]
                before = presentation(store, recording)
                page.clock.run_for(1200)
                assert presentation(store, recording) == before
                # Reproduce On Air's actual preparing CSS on an in-viewport
                # recommendation, then reveal it without moving its geometry.
                tile.evaluate("tile => tile.parentElement.classList.add('radio-session', 'is-preparing')")
                tile.scroll_into_view_if_needed()
                page.clock.run_for(1200)
                assert presentation(store, recording) == before
                tile.evaluate("tile => tile.parentElement.classList.remove('is-preparing')")
                page.wait_for_function('tile => discoveryExposure?.timers.has(tile)',
                                       arg=tile.element_handle(), polling=20)
                with page.expect_response(lambda response: response.url.endswith('/discovery/impressions')
                                          and key in response.request.post_data_json['ids']) as observed:
                    page.clock.run_for(1200)
                assert observed.value.status == 204
                assert observed.value.request.post_data_json['surface'] == 'home-discover'
                after = presentation(store, recording)
                assert after['discovery_offered_count'] == before['discovery_offered_count'] + 1
                assert after['discovery_first_shown'] is not None
                with page.expect_response(lambda response: response.url.endswith('/discovery/impressions')
                                          and key in response.request.post_data_json['ids']) as reopened:
                    page.reload()
                    page.get_by_role('tab', name='Discover', exact=True).click()
                    tile = page.locator(f'#discovery-track-grid > [data-discovery-id="{key}"]')
                    tile.scroll_into_view_if_needed()
                    page.clock.run_for(1200)
                assert reopened.value.status == 204
                original = observed.value.request.post_data_json
                repeated = reopened.value.request.post_data_json
                assert repeated['offer_id'] == original['offer_id']
                assert repeated['view_id'] != original['view_id']
                assert presentation(store, recording) == after
                assert not errors
                assert 'surface=home-discover' in caplog.text
                evidence.update(recording_id=recording, key=key, before=before, after=after,
                                request=observed.value.request.post_data_json, response=observed.value.status,
                                reopened_request=repeated, after_reopening=presentation(store, recording),
                                page_errors=errors, request_log=caplog.text)
                page.screenshot(path=report_file('visible-home-song.png'), full_page=True)
    report_file('visible-home-song.json').write_text(json.dumps(evidence, indent=2) + '\n')
