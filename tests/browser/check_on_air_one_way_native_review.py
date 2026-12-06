"""Independent ordinary On Air launch and native advancement acceptance."""

from collections import Counter
import json
from pathlib import Path
from threading import Event

import pytest
from playwright.sync_api import expect

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music  # noqa: F401
from tests.browser.test_radio_stream_queue_sync_browser import NATIVE_QUEUE
from tests.home_fixture_support import returning_listener
from tests.test_playlist_mirroring import MirrorClient


@pytest.mark.browser
@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_ordinary_seed_keeps_one_native_queue_through_two_endings(
        installed_bridge, monkeypatch, output_path):
    from yt_playlist.web import radio_recording_playback

    h = installed_bridge
    ctx, provider = h.app.state.ctx, MirrorClient()
    monkeypatch.setattr(ctx, 'client_provider', lambda: {h.main: provider})
    returning_listener(h.store, 'radio')
    for index in range(24):
        h.store.tracks.upsert_track(f'review-native-{index:02d}', f'Review Song {index}',
            f'Review Artist {index}', duration_s=180, available=True)
    before = Counter(row['video_id'] for row in h.store.history.play_events_since(0))
    release, preparing = Event(), Event()
    candidate_factory = radio_recording_playback.RadioCandidates

    def held_inputs(*args, **kwargs):
        preparing.set()
        assert release.wait(30), 'Reviewer did not release controlled preparation'
        return candidate_factory(*args, **kwargs)

    monkeypatch.setattr(radio_recording_playback, 'RadioCandidates', held_inputs)
    primary = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")

    def music_document():
        names = {f'review-native-{index:02d}': f'Review Song {index}' for index in range(24)}
        return primary + '<script>const names = ' + json.dumps(names) + ''';
          fixture.title = names[fixture.videoId] || fixture.title;
          fixture.setBar(); fixture.setMedia();
          fixture.naturalEnds = [];
          window.addEventListener('ended', event => {
            if (event.isTrusted) {
              fixture.naturalEnds.push(fixture.videoId);
              event.target.playbackRate = 1;
            }
          }, true);
          document.querySelector('video').addEventListener('playing', () => {
            fixture.audioAt ??= Date.now();
          });
        </script>''' + NATIVE_QUEUE.replace('__INITIAL_QUEUE__', '[]').replace(
            '__HOLD_REFRESH__', 'false').replace("'Song ' + Number(next.slice(-4))", 'names[next]')

    h.music_content['render'] = music_document
    music = _music(h, '?v=prior')
    music.route('**/fixture-playlist', lambda route: route.fulfill(json=[
        row['videoId'] for remote in provider.playlists.values() for row in remote['tracks']]))
    page = h.context.new_page()
    page.set_viewport_size({'width': 1440, 'height': 1000})
    destination = Path(output_path)
    destination.mkdir(parents=True, exist_ok=True)
    play_requests, snapshots = [], []
    page.on('request', lambda request: play_requests.append(request.post_data_json)
            if request.url.endswith('/play') else None)

    def snapshot():
        session = ctx.radio.session
        saved = h.store.playlists.device_playlist(session.local_id) if session else None
        return {
            'position': session.position if session else None,
            'transition': session.transition if session else None,
            'heard': [row['key'] for row in session.heard] if session else [],
            'history_counts': dict(Counter(row['video_id'] for row in h.store.history.play_events_since(0))),
            'saved': saved,
            'provider': provider.playlists,
            'controller': page.evaluate('window.playbackController.state()'),
            'now_playing': h.bridge.now_playing,
            'play_requests': play_requests,
            'music': music.evaluate('''() => ({video: fixture.videoId,
                nativeIds: fixture.nativeIds, naturalEnds: fixture.naturalEnds,
                watchCommands: fixture.watchCommands, refreshCommands: fixture.refreshCommands,
                sameDocument: window.__reviewDocument === fixture,
                sameMedia: window.__reviewMedia === document.querySelector('video'),
                paused: document.querySelector('video').paused})'''),
        }

    try:
        page.goto(h.worker.evaluate('TC_CONFIG.appOrigin') + '/#radio')
        seed = page.locator('.radio-seed').first
        expect(seed).to_be_visible(timeout=30000)
        page.evaluate('''document.addEventListener('click', event => {
          if (event.target.closest('.radio-seed-play')) window.reviewClickAt = Date.now();
        }, true)''')
        seed.hover()
        seed.locator('.radio-seed-play').click()
        music.wait_for_function('window.fixture?.audioAt && !document.querySelector("video").paused',
                                timeout=15000)
        assert not release.is_set()
        first_audio = music.evaluate('fixture.audioAt')
        click_to_media_ms = first_audio - page.evaluate('reviewClickAt')
        music.evaluate('''() => {
            window.__reviewDocument = fixture;
            window.__reviewMedia = document.querySelector('video');
        }''')
        h.eventually(lambda: preparing.is_set(), timeout=15)
        release.set()
        h.eventually(lambda: ctx.radio.session is not None, timeout=15)
        for position in range(3):
            def ready():
                session = ctx.radio.session
                saved = h.store.playlists.device_playlist(session.local_id)
                return session.position == position and len(saved['entries']) == position + 3

            h.eventually(ready, timeout=30, message=lambda: json.dumps(snapshot(), default=str))
            saved = h.store.playlists.device_playlist(ctx.radio.session.local_id)
            videos = [entry['primary_video_id'] for entry in saved['entries']]
            h.eventually(lambda: len(provider.playlists) == 1 and
                [row['videoId'] for remote in provider.playlists.values() for row in remote['tracks']] == videos,
                timeout=15)
            music.wait_for_function('''ids => {
                const queue = document.querySelector('ytmusic-player-queue').queue.store.store.getState().queue;
                return JSON.stringify(queue.items.map(item => item.playlistPanelVideoRenderer.videoId)) === JSON.stringify(ids)
                    && queue.selectedItemIndex === ids.indexOf(fixture.videoId)
                    && !document.querySelector('video').paused;
            }''', arg=videos, timeout=15000)
            page.wait_for_function('''video => {
                const state = window.playbackController.state();
                return state?.entry.videoId === video && !state.starting && !state.paused;
            }''', arg=videos[position], timeout=15000)
            assert len(play_requests) == 1
            assert music.evaluate('fixture.watchCommands') == []
            assert music.evaluate('fixture.audioAt') == first_audio
            assert music.evaluate('window.__reviewDocument === fixture && window.__reviewMedia === document.querySelector("video")')
            assert ctx.radio.session.transition == position

            def heard_once():
                counts = Counter(row['video_id'] for row in h.store.history.play_events_since(0))
                return all(counts[video] == before[video] + int(index <= position)
                           for index, video in enumerate(videos))

            h.eventually(heard_once)
            snapshots.append(json.loads(json.dumps(snapshot(), default=str)))
            (destination / 'native-one-way.json').write_text(json.dumps({
                'click_to_media_playing_ms': click_to_media_ms, 'snapshots': snapshots,
            }, indent=2, default=str))
            page.wait_for_function('''() => !document.getAnimations().some(animation =>
                animation.playState === 'running' && animation.effect.getTiming().iterations !== Infinity)''')
            page.screenshot(path=destination / f'native-slot-{position}.png', full_page=True)
            if position < 2:
                music.evaluate('''() => {
                    const media = document.querySelector('video');
                    media.loop = false;
                    media.playbackRate = 16;
                }''')
                music.wait_for_function('video => fixture.videoId === video && !document.querySelector("video").paused',
                                        arg=videos[position + 1], timeout=15000)
        assert music.evaluate('fixture.naturalEnds') == [item['music']['video'] for item in snapshots[:2]]
    except Exception:
        (destination / 'native-one-way-failure.json').write_text(json.dumps(snapshot(), indent=2, default=str))
        page.screenshot(path=destination / 'native-one-way-failure.png', full_page=True)
        raise
    finally:
        release.set()
        music.close()
        page.close()
