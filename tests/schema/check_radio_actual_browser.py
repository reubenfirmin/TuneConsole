"""Check a rendered On Air seed launch with a private actual-library snapshot."""

from collections import Counter
from functools import wraps
import socket
import time
from contextlib import closing
from urllib.parse import parse_qs, urlsplit

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.rec import group_learning, group_viz, musical_character, radio_candidates, radio_directions, scoring, stored_radio
from yt_playlist.repos import recommendation_pool_membership, radio_catalog
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_actual_library_on_air_seed_artists_are_spread_in_rendered_grid(page, monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, lambda: {}, background_work=False)
        # The snapshot may contain yesterday's active stream. These seed-launch
        # checks begin after an explicit Stop, on the private test application.
        app.state.ctx.radio.stop()
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                response = page.goto(f'http://127.0.0.1:{port}/?panel=radio', timeout=90000)
                assert response.ok
                expect(page.locator('.radio-seed-start')).to_have_count(16, timeout=90000)
                artists = page.locator('.radio-seed-info span').all_text_contents()
                assert len(artists) == 16
                counts = Counter(artist.strip().casefold() for artist in artists)
                assert max(counts.values()) == 1, counts
                page.locator('.radio-seeds').screenshot(path=report_file('radio-seed-artists-actual.png'))


@pytest.mark.browser
@pytest.mark.parametrize(('tokened', 'acknowledge', 'background_work'),
                         [(True, True, False), (False, True, False),
                          (True, False, False), (True, True, True)],
                         ids=['True', 'False', 'no-ack', 'background-work'])
def test_actual_library_on_air_hands_off_to_player(page, monkeypatch, tokened, acknowledge, background_work):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    timings = []

    def timed(owner, name):
        original = getattr(owner, name)

        @wraps(original)
        def call(*args, **kwargs):
            started = time.perf_counter()
            try:
                return original(*args, **kwargs)
            finally:
                timings.append((owner.__name__ + '.' + name, time.perf_counter() - started))

        monkeypatch.setattr(owner, name, call)

    for owner, names in (
        (radio_candidates.RadioCandidates, ('__init__', '_load', '_energy', '_read_vectors', 'sample_now', 'retain')),
        (radio_candidates, ('prepared_inputs',)),
        (stored_radio.PreparedRadio, ('__init__', 'capture_inputs')),
        (group_viz, ('prepared',)),
        (group_learning, ('current_allocation',)),
        (scoring, ('group_prior',)),
        (radio_directions.RadioDirections, ('update',)),
        (musical_character, ('load',)),
        (recommendation_pool_membership, ('page',)),
        (radio_catalog.RadioCatalogRepo, ('rotation_facts', 'recording_details', 'grouped_pool_counts')),
    ):
        for name in names:
            timed(owner, name)
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        # Measure a fresh launch, independently of a captured session whose
        # generated playlist may already have been removed from this baseline.
        with store.conn.atomic():
            store.conn.execute('UPDATE radio_sessions SET selected=0 WHERE selected=1')
        app = create_app(store, lambda: {}, background_work=background_work)
        app.state.ctx.radio.stop()
        bridge = app.state.ctx.bridge
        frames = []
        bridge._send = lambda frame: None

        def confirm_current_track(frame, *, intent=None):
            frames.append(frame)
            bridge.now_playing = {
                'video_id': parse_qs(urlsplit(frame['url']).query)['v'][0],
                'playback_id': frame['playbackId'] if tokened else None,
                'paused': False,
                'output_ready': True,
                'muted': False,
                'tab_muted': False,
            }
            bridge.now_playing_seen_at = time.monotonic()
            return True

        monkeypatch.setattr(bridge, 'send_control', confirm_current_track)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 900})
                if not acknowledge:
                    # Audio can start while its first occurrence report is lost.
                    # The accepted seed still has to populate all four streams.
                    page.route('**/radio/playing', lambda route: route.fulfill(json={'ok': True}))
                grid_started = time.perf_counter()
                response = page.goto(f'http://127.0.0.1:{port}/?panel=radio', timeout=90000)
                assert response.ok
                expect(page.locator('.radio-seed-start').first).to_be_visible(timeout=30000)
                print(f'RADIO_GRID_SECONDS={time.perf_counter() - grid_started:.3f}')
                seed = page.evaluate('''() => {
                  const radio = Alpine.$data(document.querySelector('.radio-home'));
                  const index = radio.visibleSeeds.findIndex(song => song.video_id);
                  return {index, title: radio.visibleSeeds[index]?.title};
                }''')
                assert seed['index'] >= 0, 'No rendered On Air seed has a YouTube recording'
                streams_started = time.perf_counter()
                with page.expect_response(lambda reply: reply.url.endswith('/radio/start'), timeout=60000) as started:
                    page.locator('.radio-seed-start').nth(seed['index']).click()
                launch = started.value
                print(f'RADIO_START_RESPONSE_SECONDS={time.perf_counter() - streams_started:.3f}')
                print('RADIO_SEED=' + str(seed))
                print('RADIO_LAUNCH_STATUS=' + str(launch.status))
                print('RADIO_LAUNCH_RESPONSE=' + launch.text()[:1000])
                assert launch.status == 200
                result = launch.json()
                assert result.get('ok') is True and result.get('active') is True
                assert result.get('entries')
                page.wait_for_function('''expected => {
                  const state = window.playbackController.state();
                  return state?.entry?.playlistId === expected && !state.paused && !state.starting;
                }''', arg=result['entries'][0]['playlistId'], timeout=15000)
                print(f'RADIO_CONFIRMED_AUDIO_SECONDS={time.perf_counter() - streams_started:.3f}')
                page.wait_for_function('''() => {
                  const radio = Alpine.$data(document.querySelector('.radio-home'));
                  return radio.state.directions?.length === 4 &&
                    radio.state.directions.every(branch => branch.tracks?.length);
                }''', timeout=30000)
                print(f'RADIO_STREAMS_SECONDS={time.perf_counter() - streams_started:.3f}')
                for name in sorted({name for name, _ in timings}):
                    elapsed = [seconds for operation, seconds in timings if operation == name]
                    print(f'RADIO_OPERATION={name} CALLS={len(elapsed)} SECONDS={sum(elapsed):.3f}')
                if acknowledge:
                    expect(page.locator('.radio-history tr.radio-playing')).to_have_count(1)
                else:
                    assert app.state.ctx.radio.session.position == -1
                    assert app.state.ctx.radio.session.heard == []
                page.screenshot(path=report_file('restored-radio-playback-actual.png'))
                assert len(frames) == 1
