"""A fresh document can reclaim checkpointed Radio through the real bridge route."""
import json
import re
from pathlib import Path
from time import monotonic

import pytest
from playwright.sync_api import expect
from websockets.sync.client import connect

from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN
from tests.browser.playback_socket import mock_playback


def test_saved_radio_survives_browser_restart_and_reclaims_playback(live_app, store, page):
    from tests.home_fixture_support import returning_listener
    from tests.test_playlist_mirroring import MirrorClient, settle_mirror

    identity = store.accounts.get_master_account().id
    returning_listener(store, 'radio')
    tid = store.tracks.observe_track_entry('saved-video', 'Take Me (Mixed)', 'Ajenda', now=1)
    rec = store.tracks.recording_for_source('saved-video')
    track = store.radio_catalog.details(['saved-video'])['saved-video']
    local_id = store.playlists.create_device_playlist(
        'Radio Session · Saved', [(tid, rec, None)], account_id=identity, generated=True, now=1)
    mirror = MirrorClient()
    assert settle_mirror(store.youtube, local_id, {identity: mirror}) == 'confirmed'
    remote_id = store.playlists.get_playlist(local_id).provider_playlist_id
    state = dict(version=2, phase='playing', playlist=None, local_id=local_id, app_owned=True,
        identity=None, title='Radio Session · Saved', episode_id='recovery-episode', started_at=1,
        tracks=[track], heard=[track], position=0, furthest=0, transition=0, choices={},
        directions=None)
    _, revision = store.radio_checkpoints.load()
    store.radio_checkpoints.save(json.dumps(state), expected=revision)
    page.set_viewport_size({'width': 1280, 'height': 900})
    page.goto(live_app + '/#radio')
    history_play = page.locator('[data-radio-position="0"]').first
    expect(history_play).to_be_visible(timeout=8000)
    page.reload()  # Discard the entire document's status cache.
    expect(history_play).to_be_visible(timeout=8000)
    album = page.locator('.radio-history tr[data-vid="saved-video"] td').nth(5)
    expect(album).to_have_text('—')
    expect(album).to_have_attribute('title', '')
    expect(album.locator('a')).to_have_count(0)

    player = page.locator('.global-now-playing')
    with connect(live_app.replace('http://', 'ws://') + '/bridge/ws',
                 origin=EXTENSION_ORIGIN, open_timeout=5) as extension:
        page.wait_for_function('window.playbackStatus.snapshot.connected')

        def next_player_command(timeout):
            deadline = monotonic() + timeout
            while True:
                frame = json.loads(extension.recv(timeout=max(0, deadline - monotonic())))
                if frame != {'ping': 1} and frame.get('type') != 'radio-session':
                    return frame

        # Reconnect can refresh the saved queue, but must never start playback.
        with pytest.raises(TimeoutError):
            next_player_command(.2)
        with page.expect_request('**/radio/resume') as resumed:
            history_play.click()
        assert resumed.value.post_data_json == {
            'episode_id': 'recovery-episode', 'playlist_id': local_id, 'position': 0}
        frame = next_player_command(5)
        assert frame['type'] == 'navigate'
        assert f'v=saved-video&list={remote_id}' in frame['url']
        extension.send(json.dumps({'type': 'play', 'videoId': 'saved-video', 'title': 'Take Me (Mixed)',
            'artist': 'Ajenda', 'playlist': remote_id, 'paused': False}))
        expect(player.get_by_role('button', name='Pause', exact=True)).to_be_enabled(timeout=8000)
        expect(player.locator('.hs-now')).not_to_have_class(re.compile(r'\bpaused\b'))
        expect(player.locator('.hs-eq i').first).to_have_css('animation-play-state', 'running')
        expect(page.locator('#playback-error, #navigation-error, [role="alert"]:visible')).to_have_count(0)


def test_expired_paused_display_resumes_existing_native_player(live_app, page):
    # The bridge expiry itself is covered by test_bridge_route. Control only
    # that display boundary here, retaining the real paused owner and route.
    status = {'connected': True, 'now_playing': None, 'resumable_player': {
        'video_id': 'paused-video', 'title': 'Paused song', 'artist': 'Artist', 'paused': True}}
    push = mock_playback(page, status)
    page.set_viewport_size({'width': 1280, 'height': 900})
    with connect(live_app.replace('http://', 'ws://') + '/bridge/ws',
                 origin=EXTENSION_ORIGIN, open_timeout=5) as extension:
        extension.send(json.dumps({'type': 'play', 'videoId': 'paused-video',
            'title': 'Paused song', 'artist': 'Artist', 'paused': True}))
        page.goto(live_app + '/artists')
        player = page.locator('.global-now-playing')
        play = player.get_by_role('button', name='Play', exact=True)
        expect(play).to_be_enabled()
        play.click()
        frame = json.loads(extension.recv(timeout=5))
        while frame == {'ping': 1}:
            frame = json.loads(extension.recv(timeout=5))
        assert frame == {'type': 'playpause', 'action': 'play',
            'videoId': 'paused-video', 'resumeOnly': True}
        status['now_playing'] = {**status['resumable_player'], 'paused': False}
        push()
        expect(player.get_by_role('button', name='Pause', exact=True)).to_be_enabled()
