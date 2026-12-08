"""Check Mix Tape playback handoff in the ordinary playlist UI."""

import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from playwright.sync_api import expect

from tests.browser.test_generated_launch_browser import (
    _await_playback,
    generated_board_app,
    generated_board_template,
    generation_app,
    _published_queue,
)


def _complete_queue(page, provider, selected):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        for remote, *_ in list(provider.created):
            if [track['videoId'] for track in provider._tracks.get(remote, ())] == selected:
                return remote
        page.wait_for_timeout(25)
    pytest.fail('The complete selected queue did not reach the native playlist')


@pytest.mark.browser
@pytest.mark.parametrize('generation_app', ['board'], indirect=True)
def test_home_mix_starts_and_continues_before_native_creation_then_attaches_complete_queue(
        generation_app, page, output_path, monkeypatch):
    from pathlib import Path

    _, provider, bridge, frames = generation_app
    entered, release = threading.Event(), threading.Event()
    create = provider.create_playlist

    def held_create(*args, **kwargs):
        entered.set()
        assert release.wait(15)
        return create(*args, **kwargs)

    monkeypatch.setattr(provider, 'create_playlist', held_create)
    artwork = sorted((Path(__file__).resolve().parents[2]
        / 'src/yt_playlist/web/static/vibes').glob('*.webp'))
    page.route('https://i.ytimg.com/**', lambda route: route.fulfill(
        content_type='image/webp', path=artwork[sum(route.request.url.encode()) % len(artwork)]))
    card = page.locator('#gen-wheelhouse')
    selected = card.locator('[data-tracks]').evaluate('card => JSON.parse(card.dataset.tracks).map(track => track.video_id)')
    card.locator('.gen-theme').click()
    expect(card.locator('.gen-focus')).to_be_visible()
    expect(card.locator('.gen-row')).to_have_count(len(selected))
    assert not frames and not provider.created
    page.wait_for_function('''() => [...document.querySelectorAll('#gen-wheelhouse .gen-th img')]
      .every(image => image.naturalWidth > 0)''')
    page.screenshot(path=Path(output_path) / 'mix-preview-before-play.png', full_page=True)
    try:
        with page.expect_response(lambda response: response.url.endswith('/home/generate')) as saved:
            card.get_by_role('button', name='Save and play this mix', exact=True).click()
        assert entered.wait(5)
        # Provisional creation times out after CREATE_WAIT; playback starts
        # with the bare first song without blocking on the slow create.
        deadline = time.monotonic() + 10
        while not frames and time.monotonic() < deadline:
            page.wait_for_timeout(25)
        assert len(frames) == 1 and not provider.created
        assert bridge.now_playing['video_id'] == selected[0] and not bridge.now_playing['paused']
        assert parse_qs(urlsplit(frames[0]['url']).query) == {'v': [selected[0]]}
        page.wait_for_url('**' + saved.value.json()['playlist_url'])
        page.wait_for_function('''video => {
          const state = window.playbackController.state();
          return state?.entry.videoId === video && !state.restored && !state.paused;
        }''', arg=selected[0], timeout=5000)
    finally:
        release.set()

    response = saved.value
    assert response.status == 200
    assert response.headers.get('x-mix-playback') == '1'
    remote = _complete_queue(page, provider, selected)
    assert [track['videoId'] for track in provider._tracks[remote]] == selected
    page.wait_for_function('''expected => {
      const state = window.playbackController.nativeStatus();
      return state?.now_playing?.playlist_ytm_id === expected && !state.now_playing.paused;
    }''', arg=remote, timeout=15000)
    assert bridge.now_playing is not None
    assert len(frames) == 1
    page.wait_for_url('**' + response.json()['playlist_url'])
    assert any(frame['playlist'] == remote and frame['videoIds'] == selected for frame in bridge.queue_frames)
    expect(page.locator('#playlist-track-body > tr')).to_have_count(len(selected))
    expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute(
        'data-vid', selected[0])


@pytest.mark.browser
def test_home_mix_keeps_playing_during_native_creation_failure_and_recovery(
        generation_app, page, store, monkeypatch):

    base, provider, bridge, frames = generation_app
    create_playlist = provider.create_playlist

    def rejected_create(*_args, **_kwargs):
        error = OSError('account unavailable')
        error.response = SimpleNamespace(status_code=401)
        raise error

    monkeypatch.setattr(provider, 'create_playlist', rejected_create)
    card = page.locator('#gen-wheelhouse')
    selected = card.locator('[data-tracks]').evaluate(
        'card => JSON.parse(card.dataset.tracks).map(track => track.video_id)')
    card.locator('.gen-poster-cell').first.click()
    expect(card.locator('.gen-focus')).to_be_visible()
    with page.expect_response(lambda response: response.url.endswith('/home/generate')) as saved:
        card.get_by_role('button', name='Save and play this mix', exact=True).click()

    response = saved.value
    assert response.status == 200 and response.headers.get('x-mix-playback') == '1'
    playlist = int(response.json()['playlist_url'].rsplit('/', 1)[1])
    assert [row['video_id'] for row in store.charts.playlist_tracks_detail(playlist)] == selected
    assert len(frames) == 1 and not provider.created
    assert bridge.now_playing['video_id'] == selected[0] and not bridge.now_playing['paused']

    # Account recovery completes the same saved mix through its receipt. It
    # must not replace the chosen sequence with a single-song radio queue.
    monkeypatch.setattr(provider, 'create_playlist', create_playlist)
    page.wait_for_url(base + response.json()['playlist_url'])
    expect(page.locator('#playlist-track-body > tr')).to_have_count(len(selected))
    remote = _complete_queue(page, provider, selected)
    assert [track['videoId'] for track in provider._tracks[remote]] == selected
    assert provider.added == [(remote, selected[1:])]
    _await_playback(page, remote)
    assert bridge.now_playing['video_id'] == selected[0]
    assert len(provider.created) == len(frames) == 1
    assert parse_qs(urlsplit(frames[0]['url']).query) == {'v': [selected[0]]}
    expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute(
        'data-vid', selected[0])


@pytest.mark.browser
def test_music_substitution_keeps_saved_membership_and_highlights_its_occurrence(
        generation_app, page, store, monkeypatch):
    _, provider, bridge, frames = generation_app
    get_playlist = provider.get_playlist
    reads = []

    def substituted_readback(playlist_id, **kwargs):
        detail = get_playlist(playlist_id, **kwargs)
        if any(created[0] == playlist_id for created in provider.created) and len(detail['tracks']) > 1:
            reads.append(playlist_id)
            rows = [dict(track) for track in detail['tracks']]
            rows[1]['playlistVideoId'] = rows[1]['videoId']
            rows[1]['videoId'] = 'music-playback-substitute'
            return {**detail, 'tracks': rows}
        return detail

    monkeypatch.setattr(provider, 'get_playlist', substituted_readback)
    card = page.locator('#gen-wheelhouse')
    selected = card.locator('[data-tracks]').evaluate(
        'card => JSON.parse(card.dataset.tracks).map(track => track.video_id)')
    card.locator('.gen-poster-cell').first.click()
    expect(card.locator('.gen-focus')).to_be_visible()
    with page.expect_response(lambda response: response.url.endswith('/home/generate')) as saved:
        card.get_by_role('button', name='Save and play this mix', exact=True).click()
    response = saved.value
    assert response.status == 200 and response.headers.get('x-mix-playback') == '1'
    page.wait_for_url('**' + response.json()['playlist_url'])
    remote = _complete_queue(page, provider, selected)
    _published_queue(page, store, int(response.json()['playlist_url'].rsplit('/', 1)[1]), provider)
    assert [row['videoId'] for row in provider._tracks[remote]] == selected
    assert len(provider.created) == 1
    assert sum(len(videos) for _, videos in provider.added if _ == remote) == len(selected) - 1
    bridge.now_playing = {**bridge.now_playing, 'video_id': 'music-playback-substitute',
        'queue_item': {'playlist': remote, 'video_id': selected[1], 'index': 1}}
    page.evaluate('window.playbackStatus.refresh()')
    expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute('data-vid', selected[1])
    assert len(provider.created) == len(frames) == 1
    expect(page.locator('.gen-focus, .gen-list, .gen-done')).to_have_count(0)


@pytest.mark.browser
@pytest.mark.parametrize('generation_app', ['board'], indirect=True)
def test_mix_tape_skull_advances_across_in_flight_status_adoption(
        generation_app, page, store, monkeypatch):
    import asyncio
    from yt_playlist.controllers.playback_commands import PlaybackCommands

    _, provider, bridge, _ = generation_app
    create_entered, create_release = threading.Event(), threading.Event()
    rating_entered, rating_release = threading.Event(), threading.Event()
    create_playlist = provider.create_playlist
    rate_recording = PlaybackCommands.rate_recording
    next_frames, rate_frames = [], []

    def held_create(*args, **kwargs):
        create_entered.set()
        assert create_release.wait(15)
        return create_playlist(*args, **kwargs)

    async def held_rate_recording(self, *args, **kwargs):
        rating_entered.set()
        assert await asyncio.to_thread(rating_release.wait, 15)
        return await rate_recording(self, *args, **kwargs)

    monkeypatch.setattr(provider, 'create_playlist', held_create)
    monkeypatch.setattr(PlaybackCommands, 'rate_recording', held_rate_recording)

    card = page.locator('#gen-wheelhouse')
    selected = card.locator('[data-tracks]').evaluate(
        'card => JSON.parse(card.dataset.tracks).map(track => track.video_id)')
    card.locator('.gen-poster-cell').first.click()
    expect(card.locator('.gen-focus')).to_be_visible()

    def observe_track(index, remote):
        video = selected[index]
        track = provider._catalog.get(video) or {}
        title = track.get('title') or video
        artist = ', '.join(a['name'] for a in (track.get('artists') or ()) if a.get('name')) or 'Artist'
        bridge.observe_player({
            'video_id': video,
            'title': title,
            'artist': artist,
            'playlist_ytm_id': remote,
            'queue_item': {'playlist': remote, 'video_id': video, 'index': index},
            'brand_known': True,
            'brand_id': '',
            'paused': False,
            'output_ready': True,
            'muted': False,
            'tab_muted': False,
        })

    send_control = bridge.send_control
    active_remote = {'id': None}

    def intercept_control(frame, *args, **kwargs):
        if frame.get('type') == 'rate':
            rate_frames.append(frame)
            return send_control(frame, *args, **kwargs)
        if frame.get('type') == 'next':
            next_frames.append(frame)
            idx = selected.index(frame['videoId'])
            observe_track(idx + 1, active_remote['id'])
            return True
        return send_control(frame, *args, **kwargs)

    monkeypatch.setattr(bridge, 'send_control', intercept_control)

    try:
        with page.expect_response(lambda response: response.url.endswith('/home/generate')) as saved:
            card.get_by_role('button', name='Save and play this mix', exact=True).click()
        assert create_entered.wait(5)
        page.wait_for_url('**' + saved.value.json()['playlist_url'])
        page.wait_for_function('''video => {
          const state = window.playbackController.state();
          const dock = document.querySelector('.global-now-playing');
          return state?.entry?.videoId === video && state.entry.occurrenceId &&
            !state.entry.nativeOccurrence && dock && !dock.hidden;
        }''', arg=selected[0], timeout=10000)

        # 1) Clone state.entry via real #adoptNativeYouTube while dislike POST is in flight.
        page.evaluate('window.__entryBeforeSkull = window.playbackController.state().entry')
        dock = page.locator('.global-now-playing')
        dock.get_by_role('button', name='Dislike and skip').click()
        assert rating_entered.wait(5)

        create_release.set()
        remote = _complete_queue(page, provider, selected)
        active_remote['id'] = remote
        _await_playback(page, remote)
        page.evaluate('window.playbackStatus.refresh()')
        page.wait_for_function('''video => {
          const entry = window.playbackController.state()?.entry;
          return entry && entry !== window.__entryBeforeSkull &&
            entry.videoId === video && entry.nativeOccurrence === true;
        }''', arg=selected[0], timeout=10000)
        rating_release.set()

        page.wait_for_function('''video => {
          const entry = window.playbackController.state()?.entry;
          return entry && entry.videoId === video;
        }''', arg=selected[1], timeout=10000)
        expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute(
            'data-vid', selected[1])
        assert [frame['videoId'] for frame in next_frames] == [selected[0]]
        assert any(frame['videoId'] == selected[0] and frame['likeStatus'] == 'DISLIKE'
                   and frame['skip'] is False for frame in rate_frames)

        # 2) If playback genuinely advances to another song mid-flight, do not double-skip.
        next_frames.clear()
        rating_entered.clear()
        rating_release.clear()
        dock.get_by_role('button', name='Dislike and skip').click()
        assert rating_entered.wait(5)
        observe_track(2, remote)
        page.evaluate('window.playbackStatus.refresh()')
        page.wait_for_function('''video => {
          const entry = window.playbackController.state()?.entry;
          return entry && entry.videoId === video;
        }''', arg=selected[2], timeout=10000)
        rating_release.set()
        page.wait_for_timeout(400)
        assert next_frames == []
        expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute(
            'data-vid', selected[2])
    finally:
        create_release.set()
        rating_release.set()
