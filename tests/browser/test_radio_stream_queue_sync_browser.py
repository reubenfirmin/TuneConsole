"""Switch a live stream through the real player and installed MV3 extension.

Music's queue fetch and provider are controlled; DOM, audio, bridge, selection,
saved occurrences and playback all use their production paths.
"""
import json
import re
from pathlib import Path
from threading import Event, Lock
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music, _sample  # noqa: F401
from tests.home_fixture_support import returning_listener
from tests.test_playlist_mirroring import MirrorClient, settle_mirror
from yt_playlist.integrations.youtube_music import YouTubeMusicIAO


pytestmark = pytest.mark.browser


NATIVE_QUEUE = '''<script>
  fixture.nativeIds = __INITIAL_QUEUE__;
  fixture.songTitle = id => fixture.nativeTitles?.[id] ?? ('Song ' + Number(id.slice(-4)));
  fixture.title = fixture.songTitle(fixture.videoId);
  fixture.setBar(); fixture.setMedia();
  fixture.holdRefresh = __HOLD_REFRESH__;
  fixture.refreshCommands = [];
  fixture.watchCommands = [];
  fixture.retained = fixture;
  fixture.fetchQueue = async () => {
    const ids = await (await fetch('/fixture-playlist')).json();
    if (ids.includes(fixture.videoId)) fixture.nativeIds = ids;
  };
  // Music's open playlist view reads its own rows independently of Up Next.
  const guide = document.createElement('ytmusic-guide-renderer');
  const link = document.createElement('a');
  link.href = '/playlist?list=' + fixture.playlist;
  const shelf = document.createElement('ytmusic-playlist-shelf-renderer');
  const renderPlaylist = ids => shelf.replaceChildren(...ids.map(videoId => {
    const row = document.createElement('ytmusic-responsive-list-item-renderer');
    row.data = {navigationEndpoint: {watchEndpoint: {videoId, playlistId: fixture.playlist}}};
    row.textContent = videoId;
    return row;
  }));
  link.addEventListener('click', async event => {
    event.preventDefault();
    renderPlaylist(await (await fetch('/fixture-playlist')).json());
  });
  guide.append(link);
  document.body.append(guide, shelf);
  renderPlaylist(fixture.nativeIds);
  fixture.advanceNative = () => {
    const index = Math.max(0, fixture.nativeIds.indexOf(fixture.videoId)) + 1;
    const next = fixture.nativeIds[index];
    if (!next) throw Error('Native queue exhausted');
    fixture.videoId = next;
    fixture.title = fixture.songTitle(next);
    const url = new URL(location.href);
    url.searchParams.set('v', next); url.searchParams.set('index', index);
    history.replaceState({}, '', url);
    document.querySelector('video').currentTime = 0;
    fixture.setBar(); fixture.setRating(); fixture.setMedia(); fixture.sample();
  };
  document.querySelector('video').addEventListener('ended', () => {
    fixture.advanceNative();
    void document.querySelector('video').play();
  });
  const queue = document.createElement('ytmusic-player-queue');
  queue.queue = {store: {store: {getState: () => ({queue: {
    selectedItemIndex: Math.max(0, fixture.nativeIds.indexOf(fixture.videoId)), autoplay: false,
    items: fixture.nativeIds.map((videoId, index) => ({playlistPanelVideoRenderer: {
      videoId, navigationEndpoint: {watchEndpoint: {videoId,
        playlistId: index === fixture.unidentifiedRow ? undefined : fixture.playlist,
        index: index + (fixture.rowIndexOffset || 0)}}
    }}))
  }})}}};
  document.body.append(queue);
  const app = document.createElement('ytmusic-app');
  app.polymerController = {
    getState: () => ({playerPage: {playerPageWatchNextResponse: {currentVideoEndpoint: {
      watchEndpoint: {videoId: fixture.videoId, playlistId: fixture.missingPlaylist ? undefined : fixture.playlist,
        index: fixture.nativeIds.indexOf(fixture.videoId), startTimeSeconds: 17}
    }}}}),
    handleQueueUpdateCommand(command) {
      fixture.refreshCommands.push(command);
      if (!fixture.holdRefresh) {
        void fixture.fetchQueue().then(() => {
          const watch = command.queueUpdateCommand.fetchContentsCommand.watchEndpoint;
          if (watch.videoId === fixture.videoId && fixture.nativeIds.includes(fixture.videoId)) {
            fixture.playlist = watch.playlistId;
            fixture.setMedia(); fixture.sample();
          }
        });
      }
    }
  };
  app.addEventListener('yt-navigate', async event => {
    const watch = event.detail.endpoint.watchEndpoint;
    fixture.watchCommands.push(watch);
    if (!fixture.holdRefresh) await fixture.fetchQueue();
    const expected = window.__tcRadioSession.inspect().expected;
    if (watch.playlistId !== expected.playlist || expected.videoIds[watch.index] !== watch.videoId)
      throw Error('Playback must use the saved playlist occurrence');
    fixture.playlist = watch.playlistId;
    // A known video can start before this playlist's updated membership is
    // readable. Music then has only that song loaded until a later refresh.
    if (!fixture.holdRefresh && !fixture.nativeIds.includes(watch.videoId)) fixture.nativeIds = [watch.videoId];
    fixture.videoId = watch.videoId;
    fixture.missingPlaylist = Boolean(fixture.omitIds && fixture.holdRefresh);
    fixture.title = fixture.songTitle(watch.videoId);
    const url = new URL(location.href);
    url.searchParams.set('v', watch.videoId); url.searchParams.set('list', watch.playlistId);
    url.searchParams.set('index', watch.index);
    history.replaceState({}, '', url);
    document.querySelector('video').currentTime = 0;
    fixture.setBar(); fixture.setRating(); fixture.setMedia(); fixture.sample();
    await document.querySelector('video').play();
  });
  document.body.append(app);
</script>'''


def skip_during_controller_gap(page, music, *, pause=False):
    """Expose a stale Next through both Music controls until navigation recovers."""
    music.evaluate('''() => {
        const app = document.querySelector('ytmusic-app');
        fixture.controller = app.polymerController;
        app.polymerController = null;
        fixture.blindSkips = 0;
        const blindNext = () => { fixture.blindSkips++; fixture.advanceNative(); };
        document.querySelector('ytmusic-player').playerApi.nextVideo = blindNext;
        document.querySelector('.next-button button').onclick = blindNext;
        window.addEventListener('tc-next', () => { fixture.requestAt = performance.now(); },
            {capture: true, once: true});
    }''')
    before = music.evaluate('fixture.videoId')
    dock = page.locator('.global-now-playing')
    dock.get_by_role('button', name='Next / skip', exact=True).click()
    if pause:
        music.wait_for_function('fixture.requestAt !== undefined')
        if pause == 'music':
            music.wait_for_function('performance.now() - fixture.requestAt >= 3300')
            music.locator('#play-pause-button button').click()
        else:
            dock.get_by_role('button', name='Pause', exact=True).click()
        music.wait_for_function("document.querySelector('video').paused")
        expect(dock.get_by_role('button', name='Play', exact=True)).to_be_visible()
    music.wait_for_function('performance.now() - fixture.requestAt >= 1400', timeout=10000)
    assert music.evaluate('fixture.videoId') == before
    assert music.evaluate('fixture.blindSkips') == 0
    assert music.evaluate('fixture.watchCommands') == []
    music.evaluate("document.querySelector('ytmusic-app').polymerController = fixture.controller")
    if pause:
        # Let the retained worker retry come due with a working controller.
        music.evaluate("fixture.sample()")
        music.wait_for_timeout(3500)
        assert music.evaluate('fixture.watchCommands') == []
        assert music.evaluate('fixture.videoId') == before
        assert music.evaluate("document.querySelector('video').paused")
        dock.get_by_role('button', name='Play', exact=True).click()
        music.wait_for_function("!document.querySelector('video').paused")
        assert music.evaluate('fixture.videoId') == before
        dock.get_by_role('button', name='Next / skip', exact=True).click()


def trace_radio_starts(monkeypatch):
    """Distinguish native playback starts from the regular Now Playing report."""
    from yt_playlist.library import live_plays

    starts = []
    handle = live_plays.handle_play_event

    def record_radio_start(ctx, msg, now):
        accepted = handle(ctx, msg, now)
        starts.append({'video': msg.get('videoId'), 'playlist': msg.get('playlist'),
                       'native': msg.get('nativeRadioStart', False), 'accepted': accepted})
        return accepted

    monkeypatch.setattr(live_plays, 'handle_play_event', record_radio_start)
    return starts


class HeldBrowserReply:
    """Withhold one real browser reply without freezing the coordinator.

    The original Bridge future must remain pending while urgent work uses its
    normal checkpoints. Never replace this with a wait in a domain callback:
    that would prevent the production handoff from being exercised at all.
    """
    def __init__(self, bridge, monkeypatch):
        self.entered = Event()
        self.lock = Lock()
        self.match = None
        self.request = None
        self.reply = None
        self.released = False
        send = bridge._send
        self.resolve = bridge.resolve

        async def send_request(frame):
            with self.lock:
                if self.request is None and self.match and self.match(frame):
                    self.request = frame
            await send(frame)

        def receive_reply(identity, *args, **kwargs):
            with self.lock:
                if self.request and identity == self.request['id'] and not self.released:
                    self.reply = (identity, args, kwargs)
                    self.entered.set()
                    return
            self.resolve(identity, *args, **kwargs)

        monkeypatch.setattr(bridge, '_send', send_request)
        monkeypatch.setattr(bridge, 'resolve', receive_reply)

    def release(self):
        with self.lock:
            self.released = True
            reply, self.reply = self.reply, None
        if reply is not None:
            identity, args, kwargs = reply
            self.resolve(identity, *args, **kwargs)


class HeldRadioObservation:
    """Lose passive queue readbacks while commands and real media keep moving."""
    def __init__(self, worker):
        self.worker = worker
        worker.evaluate('''() => {
            const send = tuneConsole.transport.send;
            const hold = globalThis.__heldRadioObservation = {
                active: false, entered: false, released: false, latest: null, send
            };
            tuneConsole.transport.send = frame => {
                if (hold.active && frame.type === 'radio-state') {
                    hold.entered = true; hold.latest = frame;
                    return true;
                }
                return send(frame);
            };
        }''')

    def arm(self):
        self.worker.evaluate('globalThis.__heldRadioObservation.active = true')

    def pending(self):
        return self.worker.evaluate('''() => {
            const hold = globalThis.__heldRadioObservation;
            return hold.active && hold.entered;
        }''')

    def release(self):
        # Deliver only the newest actual state. Replaying an old observation
        # after a later queue revision would manufacture a stale readback.
        self.worker.evaluate('''() => {
            const hold = globalThis.__heldRadioObservation;
            hold.active = false; hold.released = true;
            if (hold.latest) { hold.send(hold.latest); hold.latest = null; }
        }''')


@pytest.fixture
def stream_mirror(installed_bridge, monkeypatch):
    remote = MirrorClient()
    remote.hold = False
    remote.reply = HeldBrowserReply(installed_bridge.bridge, monkeypatch)
    remote.observation = HeldRadioObservation(installed_bridge.worker)
    access = YouTubeMusicIAO(installed_bridge.bridge, min_interval=0)
    append = remote.add_playlist_items

    def append_with_browser_receipt(identity, videos, *, duplicates=False):
        receipt = append(identity, videos, duplicates=duplicates)
        if remote.hold:
            remote.hold = False
            remote.reply.match = lambda frame: frame.get('url', '').endswith('/browse/edit_playlist')
            # MirrorClient supplies the controlled playlist contents; the
            # receipt takes the real IAO / Bridge / installed-extension path.
            # Apply the remote edit before its acknowledgement, as YouTube can.
            access.request('POST', 'https://music.youtube.com/youtubei/v1/browse/edit_playlist',
                           {'playlistId': identity, 'actions': []}).raise_for_status()
        return receipt

    monkeypatch.setattr(remote, 'add_playlist_items', append_with_browser_receipt)
    try:
        yield remote
    finally:
        remote.reply.release()
        remote.observation.release()


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_queue_observer_retries_when_music_navigates_between_injections(installed_bridge):
    h = installed_bridge
    music = _music(h)
    errors = []
    music.on('pageerror', lambda error: errors.append(str(error)))
    # Hold the first installation reply until navigation replaces its document.
    h.worker.evaluate('''() => {
        const execute = chrome.scripting.executeScript.bind(chrome.scripting);
        chrome.scripting.executeScript = async details => {
            const result = await execute(details);
            if (details.files?.includes('radio_session.js')) {
                chrome.scripting.executeScript = execute;
                await new Promise(resolve => { globalThis.releaseInstallation = resolve; });
            }
            return result;
        };
    }''')
    h.bridge.send_control({'type': 'radio-session', 'playlist': 'PL_fixture',
                           'videoIds': ['first', 'second'], 'refresh': True})
    h.eventually(lambda: h.worker.evaluate('typeof globalThis.releaseInstallation === "function"'))
    assert music.evaluate('!!window.__tcRadioSession')
    music.goto('https://music.youtube.com/watch?playing=true&v=first&list=PL_fixture')
    assert music.evaluate('!window.__tcRadioSession?.inspect().expected')
    h.worker.evaluate('globalThis.releaseInstallation()')
    music.wait_for_function("window.__tcRadioSession?.inspect().expected?.playlist === 'PL_fixture'", timeout=8000)
    assert music.evaluate('window.__tcRadioSession.inspect().expected.videoIds') == ['first', 'second']
    assert not errors


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize('action,missing_row,restore', [
    ('end', 8, True), ('next', 8, True), ('end', 0, True), ('end', 0, False),
    ('next', 0, False), ('other-player', None, False), ('other-row', None, False),
    ('other-missing', 0, False), ('stop', None, False), ('disconnect', 0, False),
    ('other-reconnect', 0, False), ('end-gap', 0, False), ('next-pause', 0, False),
    ('music-pause', 0, False), ('reconnect-next', None, False), ('restart-native', None, False),
    ('reconnect-native', None, False), ('restart-next', None, False),
    ('omitted', None, True),
], ids=['ended', 'next', 'opener-delayed', 'opener-held', 'opener-next',
        'other-player', 'other-row', 'other-missing', 'stop', 'disconnect', 'other-reconnect', 'end-gap', 'next-pause',
        'music-pause', 'reconnect-next', 'restart-native', 'reconnect-native', 'restart-next', 'omitted'])
def test_resume_past_stale_opener_with_one_unidentified_row(
        installed_bridge, stream_mirror, monkeypatch, action, missing_row, restore):
    h = installed_bridge
    ctx = h.app.state.ctx
    radio = ctx.radio
    returning_listener(h.store, 'radio')
    monkeypatch.setattr(ctx, 'client_provider', lambda: {h.main: stream_mirror})
    videos = ['sM9nOCcnyjY', '0mT1UkGxWTM', 'svIt-BFAIpU', 'd2L6l4CbTQ8', 'Onh1sruIQzc',
              '5IcwGm_Zark', '3ZJRZbx5gc8', 'VAif7Zh5CT8', '5PBuGYsyQs8', '9RNsL9GE9mE',
              'jqhDb86LYU0', '3ldrziHRZAg', 'qXp2NDwHPTw']
    titles = dict(zip(videos, ['Closer', 'Barbarella Reloaded', 'Nawa', 'Oblique', 'Transmission',
                               'Sternenkinder', 'Airplane', 'Io', 'The Queen Of All Everything',
                               'Lumina', 'High and Seek', 'Fade To Blue', 'IOK-1'], strict=True))
    for i, video in enumerate(videos):
        h.store.tracks.upsert_track(video, titles[video], f'Artist {i}', duration_s=180, available=True)
    rows = {row['video_id']: row for row in h.store.radio_catalog.starter_library_tracks(600)}
    monkeypatch.setattr(radio.policy, 'next_track', lambda view: next(
        (rows[v] for v in videos if rows[v]['key'] not in {t['key'] for t in view.selected}), None))
    started = radio.start(recording_key=rows[videos[0]]['key'])
    local = started['local_id']
    for index in range(11):
        h.eventually(lambda: len(h.store.playlists.device_playlist(local)['entries']) > index)
        occurrence = h.store.playlists.device_playlist(local)['entries'][index]['id']
        assert radio.rotate_recording(started['episode_id'], occurrence)['ok']
    h.eventually(lambda: len(radio.session.tracks) == 13 and
                 len(stream_mirror.playlists.get('PL_MIRROR_1', {}).get('tracks', [])) == 13)
    assert radio.session.position == 10
    resume = radio.recording_resume(local, started['episode_id'], 10)
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    page = h.context.new_page()
    page.goto(base + '/#radio')
    music = _music(h, '?playing=true&v=prior')
    errors = []
    music.on('pageerror', lambda error: errors.append(str(error)))
    primary = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")
    # The saved song is playing but absent from Music's loaded queue. Its
    # stale opener would advance to Barbarella at the next media boundary.
    stale = videos[:10] + videos[11:]
    script = NATIVE_QUEUE.replace('__INITIAL_QUEUE__', json.dumps(stale)).replace('__HOLD_REFRESH__', 'true')
    music.route('https://music.youtube.com/watch?*', lambda route: route.fulfill(
        content_type='text/html', body=primary + '<script>fixture.nativeTitles = ' + json.dumps(titles) + '</script>' + script))
    music.route('https://music.youtube.com/fixture-playlist', lambda route: route.fulfill(json=videos))
    page.evaluate('entries => { void window.playbackController.play(entries); }', resume['entries'])
    music.wait_for_url(f'**/watch?v={videos[10]}&list=PL_MIRROR_1&index=10&tcPlayback=*', timeout=15000)
    music.wait_for_function('window.fixture && window.__tcNowPoller')
    music.evaluate('''async row => {
        fixture.unidentifiedRow = row;
        fixture.missingPlaylist = fixture.omitIds = true;
        document.querySelector('ytmusic-player').playerApi.getPlaylistId = () =>
            fixture.missingPlaylist ? '' : fixture.playlist;
        const video = document.querySelector('video');
        video.src = URL.createObjectURL(await (await fetch(video.currentSrc)).blob());
        await video.play();
        video.currentTime = 10;
        video.loop = false;
    }''', missing_row)
    _sample(h, music)
    music.wait_for_function('window.__tcRadioSession?.inspect().expected?.videoIds.length === 13')
    expect(page.locator('.hs-now-title')).to_have_text(titles[videos[10]])
    page.goto(base + '/#playlists')
    page.reload()
    expect(page.locator('.global-now-playing')).to_be_visible()
    released = action in ('stop', 'disconnect')
    if released:
        def check_released():
            music.wait_for_function('() => !window.__tcRadioSession.inspect().expected', timeout=5000)
            assert h.worker.evaluate("async () => !(await chrome.storage.local.get('radio-intent'))['radio-intent']")

        if action == 'stop':
            assert page.request.post(base + '/radio/stop', data={}).json()['ok']
            check_released()
        else:
            h.restart_backend(while_offline=check_released)
    if action == 'other-reconnect':
        connection = h.bridge.connection_id
        h.drop_connection()
        music.wait_for_function('() => !window.__tcRadioSession.inspect().expected', timeout=5000)
        h.eventually(lambda: h.bridge.connected and h.bridge.connection_id != connection)
        music.wait_for_function('window.__tcRadioSession.inspect().expected?.videoIds.length === 13', timeout=10000)
    if action.startswith('other-') or released:
        # The same video and the same change of list must have different
        # successors depending only on whether TuneConsole is still active.
        music.evaluate('''async ([ids, omit]) => {
            fixture.playlist = 'PL_OTHER';
            fixture.missingPlaylist = fixture.omitIds = omit;
            fixture.nativeIds = ids;
            history.pushState({}, '', '/watch?list=PL_OTHER&index=0&v=' + ids[0]);
            const media = document.querySelector('video');
            media.currentTime = 0;
            fixture.setMedia(); fixture.sample();
            await media.play();
        }''', [[videos[10], videos[3], videos[6]], action != 'other-player'])
    if action.startswith(('reconnect-', 'restart-')):
        # Music selects the right row twice without ever switching the media.
        music.evaluate('''ids => {
            fixture.nativeIds = ids;
            fixture.missingPlaylist = false;
            const queue = document.querySelector('ytmusic-player-queue').queue.store.store;
            const state = queue.getState;
            fixture.selected = 10;
            queue.getState = () => {
                const result = state();
                result.queue.selectedItemIndex = fixture.selected;
                return result;
            };
            document.querySelector('.next-button button').onclick = () => { fixture.selected = 11; };
            document.querySelector('ytmusic-app').addEventListener('yt-navigate', event => {
                if (!fixture.acceptNavigation) {
                    fixture.selected = event.detail.endpoint.watchEndpoint.index;
                    event.stopImmediatePropagation();
                }
            }, true);
        }''', videos)
        button = (music.locator('.next-button button') if action.endswith('-native') else
                  page.locator('.global-now-playing').get_by_role('button', name='Next / skip', exact=True))
        button.click()
        music.wait_for_function('fixture.selected === 11')
        button.click()
        assert music.evaluate('fixture.videoId') == videos[10]

        def offline():
            music.wait_for_function('!window.__tcRadioSession.inspect().expected')
            music.evaluate('fixture.acceptNavigation = true; fixture.sample()')
            assert music.evaluate('fixture.watchCommands') == []

        if action.startswith('restart-'):
            h.restart_backend(while_offline=offline)
            ctx = h.app.state.ctx
            monkeypatch.setattr(ctx, 'client_provider', lambda: {h.main: stream_mirror})
            ctx.radio.prepare()
        else:
            h.drop_connection()
            offline()
        music.wait_for_function('window.__tcRadioSession.inspect().expected?.videoIds.length === 13')
        _sample(h, music)
        music.wait_for_function('id => fixture.videoId === id', arg=videos[11], timeout=8000)
        music.wait_for_function('!document.querySelector("video").paused && document.querySelector("video").currentTime > .1')
        assert music.evaluate('fixture.watchCommands.map(w => w.index)') == [11]
        assert not errors
        return
    if action == 'omitted':
        # Keep the current song but omit its successor. Music ignores the
        # first command and plays the following row at the stale index.
        music.evaluate("""ids => {
            fixture.nativeIds = ids;
            fixture.missingPlaylist = fixture.omitIds = false;
            const media = document.querySelector('video');
            document.querySelector('ytmusic-app').addEventListener('yt-navigate', event => {
                const watch = event.detail.endpoint.watchEndpoint;
                if (!fixture.wrongStart) {
                    event.stopImmediatePropagation();
                    fixture.wrongStart = watch;
                    queueMicrotask(async () => {
                        fixture.advanceNative();
                        await media.play();
                        fixture.sample();
                    });
                } else if (!fixture.allowCorrection) {
                    event.stopImmediatePropagation();
                } else if (watch.index === undefined) {
                    // Model a lookup by video ID within the saved playlist.
                    watch.index = window.__tcRadioSession.inspect().expected.videoIds.indexOf(watch.videoId);
                }
            }, true);
            fixture.sample();
            media.currentTime = media.duration - .15;
        }""", videos[:11] + videos[12:])
        expect(page.locator('.hs-now-title')).to_have_text(titles[videos[12]])
        assert music.evaluate('fixture.wrongStart.videoId') == videos[11]
        assert h.bridge.now_playing['correcting_queue']
        assert radio.session.position == 10
        music.evaluate('fixture.allowCorrection = true')
        music.wait_for_function('id => fixture.videoId === id', arg=videos[11], timeout=10000)
    elif action in ('next-pause', 'music-pause'):
        skip_during_controller_gap(page, music, pause='music' if action == 'music-pause' else True)
    elif action == 'next' and missing_row == 0:
        dock = page.locator('.global-now-playing')
        link = dock.get_by_role('link', name=re.compile(r'^Back to radio:'))
        expect(link).to_have_attribute('href', '/?panel=radio#radio')
        dock.get_by_role('button', name='Pause', exact=True).click()
        music.wait_for_function("document.querySelector('video').paused")
        expect(dock.get_by_role('button', name='Play', exact=True)).to_be_visible()
        expect(link).to_have_attribute('href', '/?panel=radio#radio')
        page.reload()
        expect(dock.get_by_role('button', name='Play', exact=True)).to_be_visible()
        expect(link).to_have_attribute('href', '/?panel=radio#radio')
        assert radio.session.position == 10
        dock.get_by_role('button', name='Play', exact=True).click()
        music.wait_for_function("!document.querySelector('video').paused")
        expect(link).to_have_attribute('href', '/?panel=radio#radio')
        skip_during_controller_gap(page, music)
    elif action == 'next':
        page.locator('.global-now-playing').get_by_role('button', name='Next / skip', exact=True).click()
    elif action == 'end-gap':
        music.evaluate("""() => {
            const app = document.querySelector('ytmusic-app');
            fixture.controller = app.polymerController;
            app.polymerController = null;
            const media = document.querySelector('video');
            media.currentTime = media.duration - .15;
        }""")
        music.wait_for_function("document.querySelector('video').ended")
        music.wait_for_timeout(1400)
        assert music.evaluate('fixture.watchCommands') == []
        music.evaluate("""() => {
            document.querySelector('ytmusic-app').polymerController = fixture.controller;
            fixture.sample();
        }""")
    else:
        music.evaluate("const media = document.querySelector('video'); media.currentTime = media.duration - .15")
    music.wait_for_function('id => fixture.videoId !== id', arg=videos[10], timeout=10000)
    if released:
        assert music.evaluate('fixture.watchCommands') == []
        assert music.evaluate('fixture.videoId') == videos[3]
        assert music.evaluate('fixture.playlist') == 'PL_OTHER'
        assert not errors
        return
    assert music.evaluate('fixture.videoId') == videos[11]
    music.wait_for_function("!document.querySelector('video').paused && document.querySelector('video').currentTime > .05")
    assert music.evaluate('fixture.playlist') == 'PL_MIRROR_1'
    assert music.evaluate('fixture.watchCommands.map(w => w.videoId)') == [videos[11]]
    expect(page.locator('.hs-now-title')).to_have_text(titles[videos[11]])
    if restore:
        music.evaluate('''async () => {
            fixture.missingPlaylist = fixture.holdRefresh = false;
            delete fixture.unidentifiedRow;
            await fixture.fetchQueue();
            fixture.sample();
        }''')
        h.eventually(lambda: radio.session.position == 11)
    music.evaluate("() => {const v = document.querySelector('video'); v.currentTime = v.duration - .15}")
    music.wait_for_function('id => fixture.videoId !== id', arg=videos[11], timeout=10000)
    assert music.evaluate('fixture.videoId') == videos[12]
    expect(page.locator('.hs-now-title')).to_have_text(titles[videos[12]])
    if not restore:
        assert music.evaluate('fixture.nativeIds') == (
            [videos[10], videos[3], videos[6]] if action.startswith('other-') else stale)
        music.evaluate('fixture.holdRefresh = fixture.missingPlaylist = false; fixture.sample()')
    h.eventually(lambda: radio.session.position == 12)
    page.goto(base + '/#radio')
    page.locator('.radio-history [data-radio-position="1"]').first.click()
    music.wait_for_function('id => window.fixture?.videoId === id', arg=videos[1])
    h.eventually(lambda: radio.session.position == 1)
    assert not errors


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize('delayed_refresh,delayed_publication,second_switch,delayed_observation,missed_dispatch,reindexed_rows,omit_ids', [
    (False, True, True, False, False, True, False),
    (True, False, False, False, False, False, False),
    (True, False, False, False, False, False, True),
], ids=['second-switch-pending-reindexed', 'next-before-queue-refresh', 'missing-playlist-ids'])
def test_stream_switch_retains_audio_and_follows_the_selected_native_tail(
        installed_bridge, monkeypatch, delayed_refresh, delayed_publication, second_switch,
        delayed_observation, missed_dispatch, reindexed_rows, omit_ids, stream_mirror, pytestconfig):
    h = installed_bridge
    artifacts = Path(pytestconfig.getoption('--output'))
    artifacts.mkdir(parents=True, exist_ok=True)
    ctx = h.app.state.ctx
    radio = ctx.radio
    returning_listener(h.store, 'radio')
    remote = stream_mirror
    monkeypatch.setattr(ctx, 'client_provider', lambda: {h.main: remote})
    # The second switch jumps to Song 5; leave enough later candidates to
    # replenish after both actual media endings as well.
    starts = trace_radio_starts(monkeypatch)
    videos = [f'switch_{index:04d}' for index in range(10)]
    for index, video in enumerate(videos):
        h.store.tracks.upsert_track(video, f'Song {index}', f'Artist {index}',
                                    duration_s=180, available=True)
    rows = {row['video_id']: row for row in h.store.radio_catalog.starter_library_tracks(600)}
    following = tuple(rows[video] for video in videos[1:])
    monkeypatch.setattr(radio.policy, 'next_track', lambda view: next(
        (row for row in following if row['key'] not in {saved['key'] for saved in view.selected}), None))
    started = radio.start(recording_key=rows[videos[0]]['key'])
    # This check starts from a rotated, prepared session; the separate
    # seed-launch browser check exercises first audio before preparation.
    assert radio.rotate_recording(started['episode_id'], started['entries'][0]['occurrenceId'])['ok']
    h.eventually(lambda: (
        not radio.session.directions_worker_active
        and len(radio.session.tracks) >= 3
        and 'PL_MIRROR_1' in remote.playlists
        and len(remote.playlists['PL_MIRROR_1']['tracks']) >= 3
        and any(branch for slot, branch in enumerate(radio.session.directions.slots)
                if slot != radio.session.directions.active)
    ))
    assert radio.work.start_worker(settle_mirror,
        args=(h.store.youtube, started['local_id'], {h.main: remote})).result(10) == 'confirmed'
    # Freeze the offered recommendations, not the worker that also replenishes
    # the saved queue after each playing observation. Disabling that scheduler
    # would make this fixture itself prevent the later playback assertions.
    monkeypatch.setattr(radio.listening, 'direction_requests', lambda *args, **kwargs: [])
    slot, branch = next((slot, branch) for slot, branch in enumerate(radio.session.directions.slots)
                        if branch and slot != radio.session.directions.active)
    branch['tracks'] = [rows[video] for video in videos[3:]]
    if second_switch:
        second_slot, second_branch = next(
            (other, proposal) for other, proposal in enumerate(radio.session.directions.slots)
            if proposal and other not in (slot, radio.session.directions.active))
        second_branch['tracks'] = [rows[video] for video in videos[5:]]

    def selected_stream_successor(view):
        # Model the production picker's active-stream selection. A shared
        # iterator would consume old-branch picks according to worker timing,
        # even after the listener has selected a different stream.
        selected = {track['key'] for track in view.selected}
        active = view.directions.slots[view.directions.active]
        return next((track for track in active['tracks'] if track['key'] not in selected), None)

    monkeypatch.setattr(radio.policy, 'next_track', selected_stream_successor)
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    page = h.context.new_page()
    browser_messages = []
    page.on('console', lambda message: browser_messages.append(message.text))
    page.on('pageerror', lambda error: browser_messages.append(str(error)))
    page.set_viewport_size({'width': 1600, 'height': 1100})
    page.goto(base + '/#radio')
    page.wait_for_function('!!window.playbackController')
    page.evaluate('window.__retainedPlayer = window.playbackController')
    music = _music(h, '?playing=true&v=prior')
    primary = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")

    def native_player(route):
        queue = [item['videoId'] for item in remote.playlists['PL_MIRROR_1']['tracks']]
        script = NATIVE_QUEUE.replace('__INITIAL_QUEUE__', json.dumps(queue)).replace(
            '__HOLD_REFRESH__', json.dumps(delayed_refresh))
        route.fulfill(content_type='text/html', body=primary + script)

    music.route('https://music.youtube.com/watch?*', native_player)
    music.route('https://music.youtube.com/fixture-playlist', lambda route: route.fulfill(json=[
        item['videoId'] for item in remote.playlists['PL_MIRROR_1']['tracks']]))
    dispatches = []
    page.on('request', lambda request: dispatches.append(request.post_data_json)
            if urlsplit(request.url).path == '/play' else None)
    page.evaluate('entries => { void window.playbackController.play(entries); }', started['entries'])
    music.wait_for_url(f'**/watch?v={videos[0]}&list=PL_MIRROR_1&index=0&tcPlayback=*', timeout=20000)
    music.wait_for_function('window.fixture && window.__tcNowPoller')
    _sample(h, music)
    try:
        page.wait_for_function('window.playbackController.state()?.paused === false')
    except Exception:
        (artifacts / 'startup-observation.json').write_text(json.dumps({
            'state': page.evaluate('window.playbackController.state()'),
            'status': page.evaluate('window.playbackStatus?.snapshot'),
            'actual': h.bridge.now_playing,
            'media': music.evaluate('({paused: document.querySelector("video").paused, '
                'ready: document.querySelector("video").readyState, video: fixture.videoId})'),
            'messages': browser_messages, 'dispatches': dispatches,
        }, indent=2))
        page.screenshot(path=artifacts / 'startup-observation.png', full_page=True)
        raise
    h.eventually(lambda: radio.session.position == 0 and radio.session.monitoring)
    token = h.bridge.now_playing['playback_id']
    initial_dispatches = len(dispatches)
    # A blob is seekable independently of the fixture HTTP server's range
    # support. Establish real mid-song audio before making the stream choice.
    music.evaluate('''async () => {
        const video = document.querySelector('video');
        video.src = URL.createObjectURL(await (await fetch(video.currentSrc)).blob());
        await video.play(); video.currentTime = 10;
    }''')
    music.wait_for_function("document.querySelector('video').currentTime >= 10")
    _sample(h, music)
    # Initial adoption may legitimately refresh an incomplete native tail.
    # Establish that saved queue before measuring the later replacement.
    music.wait_for_function('ids => JSON.stringify(fixture.nativeIds) === JSON.stringify(ids)',
                            arg=videos[:3])
    remote.hold = delayed_publication
    if delayed_observation:
        # Radio commands have no reply. Hold the independent actual-queue
        # readbacks; selecting and sounding the new tail must still work.
        remote.observation.arm()
        radio.session.wake.set()
        h.eventually(remote.observation.pending)
    music.evaluate("window.addEventListener('ended', () => { fixture.boundaryReached = true; }, true)")
    original_entries = radio.recordings.entries(radio.session)
    if reindexed_rows:
        # The native selected row still names the exact current video/playlist,
        # but its endpoint index no longer uses the saved playlist coordinates.
        # Start with no loaded successor, as in the owner's missing-tail report.
        music.evaluate('fixture.rowIndexOffset = 50; fixture.nativeIds = [fixture.videoId]')
    attempts = []
    dispatch = radio.playback.dispatch
    if missed_dispatch:
        def unavailable(request, **kwargs):
            attempts.append(request)
            return False
        monkeypatch.setattr(radio.playback, 'dispatch', unavailable)
    refreshes_before_selection = music.evaluate('fixture.refreshCommands.length')
    with page.expect_response(lambda response: urlsplit(response.url).path == '/radio/select') as receipt:
        page.locator(f'.radio-direction[data-slot="{slot}"] .radio-direction-heading').click()
    assert receipt.value.json()['ok']
    if missed_dispatch:
        h.eventually(lambda: bool(attempts))
    h.eventually(lambda: radio.session.directions.active == slot)
    if delayed_publication:
        h.eventually(remote.reply.entered.is_set)
        assert remote.reply.request['id'] in h.bridge._pending
    if delayed_observation:
        assert remote.observation.pending()
    if not missed_dispatch:
        music.wait_for_function('before => fixture.refreshCommands.length > before',
                                arg=refreshes_before_selection, timeout=15000)
    if second_switch:
        # The first response also publishes a fresh menu identity. Wait for
        # its ordinary DOM swap before clicking the second visible choice;
        # provider delivery and passive observations stay held throughout.
        expect(page.locator(f'.radio-direction[data-slot="{slot}"]')).to_have_class(
            re.compile(r'\bis-active\b'))
        with page.expect_response(lambda response: urlsplit(response.url).path == '/radio/select') as receipt:
            page.locator(f'.radio-direction[data-slot="{second_slot}"] .radio-direction-heading').click()
        assert receipt.value.json()['ok']
        h.eventually(lambda: radio.session.directions.active == second_slot)
        slot = second_slot
    selected_next = 5 if second_switch else 3
    if not missed_dispatch:
        # Receipt-free commands travel independently of the HTTP response.
        # Deliver the selected intent before deliberately forcing a real end,
        # without requiring provider publication or a passive queue readback.
        music.wait_for_function('video => window.__tcRadioSession.inspect().expected?.videoIds[1] === video',
                                arg=videos[selected_next], timeout=15000)
    saved = h.store.playlists.device_playlist(started['local_id'])
    assert saved['entries'][0]['id'] == started['entries'][0]['occurrenceId']
    assert saved['entries'][1]['identity_key'] == rows[videos[selected_next]]['key']
    expect(page.locator(f'.radio-direction[data-slot="{slot}"]')).to_have_class(
        re.compile(r'\bis-active\b'))
    assert music.evaluate('!document.querySelector("video").paused && fixture.retained === fixture')
    assert music.evaluate('document.querySelector("video").currentTime') >= 10
    _sample(h, music)
    page.wait_for_function('''() => Math.abs(window.playbackController.state().position -
        window.playbackStatus.snapshot.now_playing.position) < 2''')
    assert radio.session.position == 0 and radio.session.transition == 0
    assert len(dispatches) == initial_dispatches
    for command in music.evaluate('fixture.refreshCommands'):
        watch = command['queueUpdateCommand']['fetchContentsCommand']['watchEndpoint']
        assert watch['videoId'] == videos[0]
        assert 'index' not in watch and 'startTimeSeconds' not in watch
    heard = [videos[0]]
    if omit_ids:
        music.evaluate('''() => {
            fixture.omitIds = true;
            fixture.unidentifiedRow = 0;
            document.querySelector('ytmusic-player').playerApi.getPlaylistId = () =>
                fixture.missingPlaylist ? '' : fixture.playlist;
        }''')
    if delayed_refresh:
        assert music.evaluate('fixture.nativeIds') == videos[:3]
    elif not delayed_publication and not delayed_observation:
        # One-way membership ensures the selected stream's songs on the mirror
        # without waiting for background mirror removal of superseded entries.
        music.wait_for_function('ids => ids.every(id => fixture.nativeIds.includes(id))',
                                arg=[videos[0], *videos[selected_next:selected_next + 2]],
                                timeout=15000)
    capture_name = ('pending-observation' if delayed_observation else
                    'pending-publication' if delayed_publication else str(delayed_refresh))
    if second_switch:
        capture_name += '-second-switch'
    if missed_dispatch:
        capture_name += '-missed-update'
    if reindexed_rows:
        capture_name += '-reindexed-rows'
    if omit_ids:
        capture_name += '-missing-ids'
    page.screenshot(path=artifacts / f'stream-{capture_name}-before-end.png', full_page=True)
    if missed_dispatch:
        # The stream choice succeeds without a receipt. If its dispatch was
        # lost and Music starts the old successor, adopt that actual song in
        # the app and the saved queue before continuing the chosen stream.
        music.evaluate('''() => {
            const video = document.querySelector('video');
            video.loop = false; video.currentTime = video.duration - .15;
        }''')
        music.wait_for_function('id => fixture.videoId === id && !document.querySelector("video").paused', arg=videos[1])
        _sample(h, music)
        page.wait_for_function('id => window.playbackController.state()?.entry.videoId === id', arg=videos[1])
        expect(page.locator('.hs-now-title')).to_have_text('Song 1')
        expect(page.locator('tr.radio-playing')).to_have_attribute('data-recording-key', rows[videos[1]]['key'])
        heard.append(videos[1])
        h.eventually(lambda: [track['video_id'] for track in radio.session.heard] == heard)
        adopted = h.store.playlists.device_playlist(started['local_id'])['entries']
        assert adopted[1]['id'] == original_entries[1]['occurrenceId']
        assert adopted[2]['identity_key'] == rows[videos[3]]['key']
        assert len(dispatches) == initial_dispatches
        assert remote.observation.pending()
        remote.observation.release()
        # Delivery was unavailable through the first actual native transition.
        # Restore it only after that song has independently been adopted, then
        # let ordinary maintenance repair the chosen continuation.
        monkeypatch.setattr(radio.playback, 'dispatch', dispatch)
        radio.session.wake.set()
        repaired = videos[:2] + videos[3:5]
        h.eventually(lambda: [item['videoId'] for item in remote.playlists['PL_MIRROR_1']['tracks']] == repaired)
        music.wait_for_function('ids => JSON.stringify(fixture.nativeIds) === JSON.stringify(ids)', arg=repaired)
    for offset, video in enumerate(videos[selected_next:selected_next + 2]):
        if delayed_refresh and offset == 0:
            skip_during_controller_gap(page, music)
            music.wait_for_function('id => fixture.videoId === id', arg=video, timeout=10000)
        else:
            # Music's target listener would use its stale loaded successor
            # unless the extension selects the saved occurrence.
            if omit_ids:
                # Reintroduce the stale opener at the boundary. Music would
                # autoplay row one of the previous stream.
                music.evaluate('ids => {fixture.nativeIds = ids; fixture.holdRefresh = true}', videos[:3])
            music.evaluate('''() => {
                const video = document.querySelector('video');
                video.loop = false;
                video.currentTime = video.duration - .15;
            }''')
            if omit_ids:
                music.wait_for_function('id => fixture.videoId === id', arg=video, timeout=10000)
                music.evaluate('fixture.holdRefresh = fixture.missingPlaylist = false; fixture.sample()')
        _sample(h, music)
        title = f'Song {int(video[-4:])}'
        try:
            page.wait_for_function('title => window.playbackController.state()?.entry.title === title', arg=title, timeout=15000)
        except Exception:
            (artifacts / f'stream-{capture_name}-transition-{offset}.json').write_text(json.dumps({
                'expected': title, 'state': page.evaluate('window.playbackController.state()'),
                'status': page.evaluate('window.playbackStatus.snapshot'), 'actual': h.bridge.now_playing,
                'extension': music.evaluate('window.__tcRadioSession.inspect()'),
                'music': music.evaluate('({video: fixture.videoId, native: fixture.nativeIds, '
                    'watch: fixture.watchCommands, refresh: fixture.refreshCommands, '
                    'paused: document.querySelector("video").paused, ended: document.querySelector("video").ended})'),
                'saved': h.store.playlists.device_playlist(started['local_id']),
                'heard': radio.session.heard, 'dispatches': dispatches, 'messages': browser_messages,
            }, indent=2))
            page.screenshot(path=artifacts / f'stream-{capture_name}-transition-{offset}.png', full_page=True)
            raise
        expect(page.locator('tr.radio-playing')).to_have_attribute('data-recording-key', rows[video]['key'])
        if (delayed_publication or delayed_observation) and not missed_dispatch and offset == 0:
            # The selected successor is already sounding while the provider
            # or earlier observation reply is still unavailable.
            assert music.evaluate('fixture.videoId') == video
            assert music.evaluate('!document.querySelector("video").paused')
            if delayed_publication:
                assert remote.reply.request['id'] in h.bridge._pending
                remote.reply.release()
            if delayed_observation:
                assert remote.observation.pending()
                remote.observation.release()
        heard.append(video)
        h.eventually(lambda: [track['video_id'] for track in radio.session.heard] == heard)
        h.eventually(lambda: (
            len(h.store.playlists.device_playlist(started['local_id'])['entries']) == len(heard) + 2
            and {row['primary_video_id'] for row in h.store.playlists.device_playlist(
                started['local_id'])['entries']}.issubset(
                    {row['videoId'] for row in remote.playlists['PL_MIRROR_1']['tracks']})
        ), message=lambda: json.dumps({
                'remote': [row['videoId'] for row in remote.playlists['PL_MIRROR_1']['tracks']],
                'saved': [row['primary_video_id'] for row in h.store.playlists.device_playlist(
                    started['local_id'])['entries']], 'heard': heard}))
        assert radio.session.transition == len(heard) - 1
        assert len(dispatches) == initial_dispatches
        assert h.bridge.now_playing['playback_id'] == token
        assert music.evaluate('fixture.retained === fixture && !document.querySelector("video").paused')
        assert page.evaluate('window.__retainedPlayer === window.playbackController')
        plays = []

        def heard_once():
            plays[:] = [event['video_id'] for event in h.store.history.play_events_since(0)]
            return plays.count(video) == 1

        try:
            h.eventually(heard_once, message=lambda: f'Expected one listen for {video}, found {plays.count(video)}')
        finally:
            (artifacts / f'stream-{capture_name}-listen-{offset}.json').write_text(json.dumps({
                'expected': video, 'count': plays.count(video), 'plays': plays, 'starts': starts,
                'native': music.evaluate('fixture.videoId'), 'bridge': h.bridge.now_playing,
                'radio_playlists': h.store.playlists.radio_playlist_ids(),
                'active_mirrors': sorted(h.store.radio_checkpoints.protected_app_mirrors()),
                'player': page.evaluate('window.playbackController.state()'),
                'session_position': radio.session.position, 'pending': h.store.playback_feedback.pending(),
            }, indent=2))
        discarded = videos[2:3] if missed_dispatch else videos[1:selected_next]
        assert not set(discarded).intersection(plays)
        for earlier in videos[selected_next:selected_next + offset]:
            assert plays.count(earlier) == 1, (earlier, plays)
        if delayed_refresh and offset == 0:
            assert music.evaluate('fixture.nativeIds') == videos[:3]
            assert music.evaluate('window.__tcRadioSession.inspect().native.selectedIndex') == 0
            assert music.evaluate('window.__tcRadioSession.inspect().pageVideoIds') == videos[:3]
            position = music.evaluate('document.querySelector("video").currentTime')
            music.evaluate('fixture.holdRefresh = false')
            music.wait_for_function('''ids => {
                const state = window.__tcRadioSession.inspect();
                return state.page_synced && state.playback_synced && state.native.selectedIndex === 1 &&
                    JSON.stringify(state.native.videoIds) === JSON.stringify(ids);
            }''', arg=[videos[0], *videos[3:6]], timeout=20000)
            assert music.evaluate('fixture.videoId') == video
            assert music.evaluate('Boolean(fixture.missingPlaylist)') == omit_ids
            if omit_ids:
                state = music.evaluate('window.__tcRadioSession.inspect()')
                assert not state['player']['playlist_ytm_id'] and state['endpointState'] == 'no-playlist'
            assert music.evaluate('document.querySelector("video").currentTime') >= position
            assert len(music.evaluate('fixture.watchCommands')) == 1
        # The previous song's late end shares the document token.
        h.bridge.track_ended(heard[-2], token)
        _sample(h, music)
        assert page.evaluate('window.playbackController.state().entry.videoId') == video
        music.wait_for_function('ids => ids.every(id => fixture.nativeIds.includes(id))',
                                arg=[row['primary_video_id'] for row in h.store.playlists.device_playlist(
                                    started['local_id'])['entries']])
    page.screenshot(path=artifacts / f'stream-{capture_name}-selected.png', full_page=True)
    assert remote.creations == 1
    assert [track['video_id'] for track in radio.session.heard] == heard
    watches = music.evaluate('fixture.watchCommands')
    assert all(watch['videoId'] in heard[1:] for watch in watches)
    assert len(watches) == len({watch['videoId'] for watch in watches})
    if delayed_publication:
        assert remote.reply.released and remote.reply.request['id'] not in h.bridge._pending
    if delayed_observation:
        assert not remote.observation.pending()
    assert videos[2] not in heard
    music.close()
    page.close()
