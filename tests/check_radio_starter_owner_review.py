"""Independent review of issuing and using a menu before SQL publication."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import socket
from threading import Event, get_ident

from fastapi.testclient import TestClient
import pytest
from playwright.sync_api import expect
import uvicorn

from tests.conftest import FakeClient
from tests.home_fixture_support import returning_listener
from tests.live_server import LiveServer
from yt_playlist.core import recommendation_setting_outputs
from yt_playlist.core.store import Store
from yt_playlist.core.worker_coordinator import URGENT
from yt_playlist.rec import choice_evidence
from yt_playlist.web.app import create_app


def starter_app(store):
    account = store.accounts.upsert_account('Private review', None, True)
    for index in range(4):
        store.tracks.upsert_track(f'review-song-{index}', f'Review song {index}',
                                  f'Review artist {index}', duration_s=180,
                                  available=True, created_at=1)
    returning_listener(store, 'radio', 'mixes', now=1000)
    return create_app(store, lambda: {account: FakeClient()}, now_fn=lambda: 1000.,
                      background_work=False)


def menu_choices(menu):
    # Live offer-history diagnostics may advance after the evidence drain.
    # The listener must retain the same menu, recordings, order and sources.
    return menu['menu_id'], [
        tuple(track.get(key) for key in ('recording_id', 'key', 'video_id', 'title', 'artist'))
        for track in menu['tracks']]


@pytest.mark.parametrize('failure', [None, 'reserve', 'file', 'publish'])
def test_overlapping_http_choices_remain_usable_and_publish_after_writer_release(
        file_backed_store, monkeypatch, record_property, failure):
    store = file_backed_store
    app = starter_app(store)
    work = app.state.ctx.work
    entered, release = Event(), Event()
    phases = []

    def occupy_writer():
        entered.set()
        assert release.wait(30), 'Review did not release the writer'

    def inspect(phase, target):
        def observed(*args, **kwargs):
            phases.append((phase, store.conn.execute('PRAGMA query_only').fetchone()[0],
                           work.coordinator.writing, get_ident()))
            if failure == phase:
                raise OSError('Controlled private publication failure')
            return target(*args, **kwargs)
        return observed

    monkeypatch.setattr(recommendation_setting_outputs, 'prepare_record',
                        inspect('prepare', recommendation_setting_outputs.prepare_record))
    monkeypatch.setattr(store.settings.repository, 'reserve_output_file',
                        inspect('reserve', store.settings.repository.reserve_output_file))
    monkeypatch.setattr(store.settings.files, 'publish_reserved',
                        inspect('file', store.settings.files.publish_reserved))
    monkeypatch.setattr(store.settings.repository, 'set_values',
                        inspect('publish', store.settings.repository.set_values))
    with TestClient(app, base_url='http://localhost') as client:
        held = work.coordinator.submit(occupy_writer, priority=URGENT,
                                       name='private-review-writer-hold')
        assert entered.wait(5)
        try:
            with ThreadPoolExecutor(max_workers=2) as requests:
                pending = [requests.submit(client.get, '/radio/seeds') for _ in range(2)]
                replies = [request.result(timeout=5) for request in pending]
            assert all(reply.status_code == 200 for reply in replies)
            first, second = [reply.json() for reply in replies]
            assert first == second and len(first['tracks']) == 4
            assert first['menu_id']
            assert store.settings.get_setting('radio_seed_offer') is None
            assert not release.is_set() and not held.done()
            for request in ({}, {'recording_key': first['tracks'][-1]['key'],
                                 'menu_id': first['menu_id']}):
                response = client.post('/radio/seed', json=request)
                assert response.status_code == 200, response.text
                result = response.json()
                assert result['ok']
                chosen = first['tracks'][-1 if request else 0]
                assert result['entry']['recordingKey'] == chosen['key']
                assert result['entry']['videoId'] == chosen['video_id']
            assert app.state.ctx.radio.session is None
            evidence = choice_evidence.opportunity(store, first['menu_id'])
            assert [option['tracks'][0]['recording_id'] for option in evidence['options']] == [
                track['recording_id'] for track in first['tracks']]
            record_property('before_writer_release', {'menu': first, 'automatic_and_selected_sources': True})
        finally:
            release.set()
        held.result(timeout=5)
        assert work.wait(10)
        record_property('publication_phases', phases)
        for phase, query_only, writing, _ in phases:
            assert (query_only, writing) == ((1, False) if phase in ('prepare', 'file') else (0, True))
        assert len({thread for phase, _, _, thread in phases if phase in ('reserve', 'publish')}) == 1
        refreshed = client.get('/radio/seeds').json()
        record_property('refreshed_menu', refreshed)
        assert menu_choices(refreshed) == menu_choices(first)
        if failure:
            assert store.settings.get_setting('radio_seed_offer') is None
        else:
            saved = json.loads(store.settings.get_setting('radio_seed_offer'))
            assert menu_choices(saved) == menu_choices(first)
            record_property('saved_menu', saved)

    if failure is None:
        reopened = Store.open_current(store._db_path)
        with closing(reopened.conn):
            restarted = create_app(reopened, dict, now_fn=lambda: 1000., background_work=False)
            with TestClient(restarted, base_url='http://localhost') as client:
                assert restarted.state.ctx.radio.offer is None
                assert menu_choices(client.get('/radio/seeds').json()) == menu_choices(first)
                record_property('restarted_menu', first)


@pytest.mark.browser
def test_find_starter_songs_retries_real_generation_and_resolves_clicked_card(
        page, file_backed_store, pytestconfig, record_property):
    from pathlib import Path

    store = file_backed_store
    app = starter_app(store)
    first_attempt = []
    # Reproduce the visible empty state once, then let the owner's Find button
    # reach the real selection endpoint and real recording/source resolver.
    def first_unavailable(route):
        first_attempt.append(route.request.url)
        route.fulfill(status=503, json={})
        page.unroute('**/radio/seeds', first_unavailable)

    page.route('**/radio/seeds', first_unavailable)
    # The transport and session publication are deliberately held outside this
    # starter-generation review; no installed player or extension is addressed.
    playback = []
    page.route('**/play', lambda route: (playback.append(route.request.post_data_json),
                                        route.fulfill(json={'ok': False})))
    page.route('**/bridge/status', lambda route: route.fulfill(json={'connected': True}))
    page.route('**/home/tv/takeover', lambda route: route.fulfill(json={'ok': True}))
    with closing(socket.socket()) as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
        with LiveServer(server, sockets=[sock]):
            page.set_viewport_size({'width': 1600, 'height': 1100})
            page.goto(f'http://127.0.0.1:{port}/?panel=directions')
            tab = page.get_by_role('tab', name='On air', exact=True)
            expect(tab).to_be_visible()
            tab.click()
            find = page.get_by_role('button', name='Find starter songs', exact=True)
            expect(find).to_be_visible()
            output = Path(pytestconfig.getoption('--output'))
            output.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=output / 'find-starters-empty.png', full_page=True)
            find.click()
            cards = page.locator('.radio-seed-start')
            expect(cards).to_have_count(4)
            expect(cards.first).to_be_visible()
            cards.first.hover()
            page.screenshot(path=output / 'find-starters-populated.png', full_page=True)
            chosen = page.evaluate("() => JSON.parse(JSON.stringify(Alpine.$data(document.querySelector('.radio-home')).visibleSeeds[0]))")
            with page.expect_response('**/radio/seed') as resolved:
                cards.first.click()
            response = resolved.value
            assert response.status == 200
            result = response.json()
            assert result['ok'] and result['entry']['recordingKey'] == chosen['key']
            assert result['entry']['videoId'] == chosen['video_id']
            record_property('ordinary_find_and_click', {'attempts': len(first_attempt),
                            'chosen': chosen, 'resolved': result})
