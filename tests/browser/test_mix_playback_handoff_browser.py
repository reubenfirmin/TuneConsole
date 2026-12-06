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
        if provider.created:
            remote = provider.created[0][0]
            if [track['videoId'] for track in provider._tracks[remote]] == selected:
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
        assert len(frames) == 1 and not provider.created
        assert bridge.now_playing['video_id'] == selected[0] and not bridge.now_playing['paused']
        assert parse_qs(urlsplit(frames[0]['url']).query) == {'v': [selected[0]]}
        page.wait_for_url('**' + saved.value.json()['playlist_url'])
        page.wait_for_function('''video => {
          const state = window.playbackController.state();
          return state?.entry.videoId === video && !state.restored && !state.paused;
        }''', arg=selected[0], timeout=5000)
        assert bridge._mixed_playback == (selected[0], frames[0]['playbackId'])
        bridge.track_ended(selected[0], frames[0]['playbackId'])
        page.wait_for_function('video => window.playbackController.state()?.entry.videoId === video',
                               arg=selected[1], timeout=5000)
        deadline = time.monotonic() + 5
        while len(frames) < 2 and time.monotonic() < deadline:
            page.wait_for_timeout(25)
        assert len(frames) == 2 and not provider.created
        assert bridge.now_playing['video_id'] == selected[1] and not bridge.now_playing['paused']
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
    assert len(frames) == 2
    page.wait_for_url('**' + response.json()['playlist_url'])
    assert any(frame['playlist'] == remote and frame['videoIds'] == selected for frame in bridge.queue_frames)
    expect(page.locator('#playlist-track-body > tr')).to_have_count(len(selected))
    expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute(
        'data-vid', selected[1])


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
    assert provider.added == [(remote, selected)]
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
    deadline = time.monotonic() + 10
    while not reads and time.monotonic() < deadline:
        page.wait_for_timeout(25)
    assert [row['videoId'] for row in provider._tracks[remote]] == selected
    assert reads, 'The saved membership must be verified after the mirror write'
    assert len(provider.created) == 1
    assert sum(len(videos) for _, videos in provider.added if _ == remote) == len(selected)
    bridge.now_playing = {**bridge.now_playing, 'video_id': 'music-playback-substitute',
        'queue_item': {'playlist': remote, 'video_id': selected[1], 'index': 1}}
    page.evaluate('window.playbackStatus.refresh()')
    expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute('data-vid', selected[1])
    assert len(provider.created) == len(frames) == 1
    expect(page.locator('.gen-focus, .gen-list, .gen-done')).to_have_count(0)
