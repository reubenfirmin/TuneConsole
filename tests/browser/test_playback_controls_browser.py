"""Document shortcuts reach the connected player after album interactions."""
import json
import urllib.request

import pytest
from playwright.sync_api import expect
from websockets.sync.client import connect

from tests.browser.test_artist_album_browser import live_artist_app  # noqa: F401
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN

pytestmark = pytest.mark.browser


@pytest.mark.parametrize('width', [1280])
def test_album_space_and_media_actions_reach_the_connected_player(live_artist_app, page, width):
    base = live_artist_app['base']
    page.set_viewport_size({'width': width, 'height': 1000})
    page.add_init_script('''
        window.mediaActions = {};
        const setActionHandler = navigator.mediaSession.setActionHandler.bind(navigator.mediaSession);
        navigator.mediaSession.setActionHandler = (name, callback) => {
            window.mediaActions[name] = callback;
            setActionHandler(name, callback);
        };
    ''')
    page.route('**/play', lambda route: route.fulfill(json={'ok': True}))
    page.route('**/api/music/play', lambda route: route.fulfill(json={'status': 'playing'}))
    with connect(base.replace('http://', 'ws://') + '/bridge/ws',
                 origin=EXTENSION_ORIGIN, open_timeout=5) as extension:
        def heartbeat(paused):
            extension.send(json.dumps({'type': 'now-heartbeat', 'videoId': 'v1',
                'title': 'SongA', 'artist': 'Artist X', 'paused': paused}))

        def commanded(action, paused):
            frame = json.loads(extension.recv(timeout=5))
            while frame == {'ping': 1}:
                frame = json.loads(extension.recv(timeout=5))
            assert frame == {'type': 'playpause', 'action': action, 'videoId': 'v1'}
            heartbeat(paused)
            page.evaluate('window.playbackStatus.refresh()')
            expect(player.get_by_role('button', name='Play' if paused else 'Pause', exact=True)).to_be_visible()
            expect(page).to_have_url(base + '/album?browse=MPREb_x')

        heartbeat(False)
        page.goto(base + '/album?browse=MPREb_x')
        player = page.locator('.global-now-playing')
        expect(player).to_be_visible()
        # The ordinary recording control stays focused after launch. Space must
        # pause the current playback rather than launch the song a second time.
        play = page.locator('.track-table .pl-play').first
        play.click()
        expect(play).to_be_focused()
        with page.expect_response('**/now-playing/toggle?*', timeout=3000) as response:
            page.keyboard.press('Space')
        assert response.value.json() == {'ok': True}
        commanded('pause', True)
        with page.expect_response('**/now-playing/toggle?*', timeout=3000) as response:
            page.keyboard.press('MediaPlayPause')
        assert response.value.json() == {'ok': True}
        commanded('play', False)
        with page.expect_response('**/now-playing/toggle?*', timeout=3000) as response:
            page.evaluate('() => { window.mediaActions.pause(); }')
        assert response.value.json() == {'ok': True}
        commanded('pause', True)
        with page.expect_response('**/now-playing/toggle?*', timeout=3000) as response:
            page.evaluate('() => { window.mediaActions.play(); }')
        assert response.value.json() == {'ok': True}
        commanded('play', False)
        # A different page and browser history restore the same document controls.
        page.goto(base + '/artists')
        expect(page.locator('.global-now-playing')).to_be_visible()
        page.go_back()
        expect(player).to_be_visible()
        page.locator('.track-table .pl-play').first.focus()
        with page.expect_response('**/now-playing/toggle?*', timeout=3000) as response:
            page.keyboard.press('Space')
        assert response.value.json() == {'ok': True}
        commanded('pause', True)


def test_space_toggles_reliably_within_poll_window_and_updates_dock(live_artist_app, page):
    """#2391: Space resolves against live server state even while tab status is stale."""
    import time

    base = live_artist_app['base']
    page.set_viewport_size({'width': 1280, 'height': 1000})
    with connect(base.replace('http://', 'ws://') + '/bridge/ws',
                 origin=EXTENSION_ORIGIN, open_timeout=5) as extension:
        def next_frame():
            frame = json.loads(extension.recv(timeout=5))
            while frame == {'ping': 1}:
                frame = json.loads(extension.recv(timeout=5))
            return frame

        def wait_server_status(predicate):
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                with urllib.request.urlopen(base + '/bridge/status', timeout=2) as resp:
                    data = json.loads(resp.read().decode())
                if predicate(data):
                    return data
                time.sleep(0.025)
            raise AssertionError('Timed out waiting for server bridge status')

        extension.send(json.dumps({
            'type': 'now-heartbeat', 'videoId': 'v1', 'title': 'SongA', 'artist': 'Artist X',
            'paused': False, 'metadataVerified': True,
        }))
        page.goto(base + '/album?browse=MPREb_x')
        player = page.locator('.global-now-playing')
        expect(player.get_by_role('button', name='Pause', exact=True)).to_be_visible()

        # Freeze the tab's /bridge/status cache at the pre-command snapshot to simulate
        # pressing Space / clicking dock inside the 2.5-3.0s poll window.
        stale = {
            'connected': True,
            'now_playing': {'video_id': 'v1', 'title': 'SongA', 'artist': 'Artist X', 'paused': False},
        }
        stale_route = lambda route: route.fulfill(json=stale)
        page.route('**/bridge/status', stale_route)

        # 1) Space pauses, extension reports pause over WS, and a second Space while
        # the tab snapshot is still stale (paused=false) must resume instead of re-pausing.
        with page.expect_response('**/now-playing/toggle?*', timeout=3000) as first:
            page.keyboard.press('Space')
        assert first.value.json() == {'ok': True}
        assert next_frame() == {'type': 'playpause', 'action': 'pause', 'videoId': 'v1'}
        extension.send(json.dumps({
            'type': 'pevent', 'kind': 'state', 'state': 'paused',
            'videoId': 'v1', 'position': 12, 'duration': 200,
        }))
        wait_server_status(lambda d: (d.get('now_playing') or {}).get('paused') is True)
        assert page.evaluate("() => window.playbackStatus.snapshot.now_playing.paused") is False

        with page.expect_response('**/now-playing/toggle?*', timeout=3000) as second:
            page.keyboard.press('Space')
        assert second.value.json() == {'ok': True}
        assert next_frame() == {'type': 'playpause', 'action': 'play', 'videoId': 'v1'}

        # 2) Clicking dock .hs-playpause then pressing Space while tab snapshot is still stale
        # also resumes via server-side toggle.
        extension.send(json.dumps({
            'type': 'pevent', 'kind': 'state', 'state': 'playing',
            'videoId': 'v1', 'position': 13, 'duration': 200,
        }))
        wait_server_status(lambda d: (d.get('now_playing') or {}).get('paused') is False)
        with page.expect_response('**/now-playing/toggle?*', timeout=3000) as dock_click:
            player.locator('.hs-playpause').click()
        assert dock_click.value.json() == {'ok': True}
        assert next_frame() == {'type': 'playpause', 'action': 'pause', 'videoId': 'v1'}
        extension.send(json.dumps({
            'type': 'pevent', 'kind': 'state', 'state': 'paused',
            'videoId': 'v1', 'position': 14, 'duration': 200,
        }))
        wait_server_status(lambda d: (d.get('now_playing') or {}).get('paused') is True)
        assert page.evaluate("() => window.playbackStatus.snapshot.now_playing.paused") is False

        with page.expect_response('**/now-playing/toggle?*', timeout=3000) as after_dock:
            page.keyboard.press('Space')
        assert after_dock.value.json() == {'ok': True}
        assert next_frame() == {'type': 'playpause', 'action': 'play', 'videoId': 'v1'}

        # 3) Native track advance inside the poll window: Space targets the live song (v2),
        # not the tab's stale cached v1.
        extension.send(json.dumps({
            'type': 'now-heartbeat', 'videoId': 'v2', 'title': 'SongB', 'artist': 'Artist X',
            'paused': False, 'metadataVerified': True,
        }))
        wait_server_status(lambda d: (d.get('now_playing') or {}).get('video_id') == 'v2')
        assert page.evaluate("() => window.playbackStatus.snapshot.now_playing.video_id") == 'v1'

        # 4) Unroute /bridge/status and stop the 2.5s periodic poll: the follow-up refresh
        # (~250ms) updates the dock icon promptly without waiting for a periodic poll.
        page.unroute('**/bridge/status', stale_route)
        page.evaluate('() => window.playbackStatus.stop()')
        released = False
        held_status = []

        def hold_status(route):
            if released:
                route.continue_()
            else:
                held_status.append(route)

        page.route('**/bridge/status', hold_status)
        try:
            with page.expect_response('**/now-playing/toggle?*', timeout=5000) as advanced:
                page.keyboard.press('Space')
            assert advanced.value.json() == {'ok': True}
            assert next_frame() == {'type': 'playpause', 'action': 'pause', 'videoId': 'v2'}
            extension.send(json.dumps({
                'type': 'pevent', 'kind': 'state', 'state': 'paused',
                'videoId': 'v2', 'position': 1, 'duration': 200,
            }))
            wait_server_status(lambda d: (d.get('now_playing') or {}).get('paused') is True)
            released = True
            while held_status:
                held_status.pop(0).continue_()
            page.unroute('**/bridge/status', hold_status)
        finally:
            released = True
            while held_status:
                held_status.pop(0).abort()
            page.unroute('**/bridge/status', hold_status)
        expect(player.get_by_role('button', name='Play', exact=True)).to_be_visible(timeout=5000)
