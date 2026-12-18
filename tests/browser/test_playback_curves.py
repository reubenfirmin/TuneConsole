"""Real media capture, extension transport and track list backgrounds."""
import re
import time
import wave
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from PIL import Image, ImageChops
from playwright.sync_api import expect

from tests import road_trip_support
from tests.browser.radio_ui_support import _radio_ui_session
from tests.browser.test_artist_album_browser import live_artist_app  # noqa: F401
from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music, _sample  # noqa: F401
from tests.browser.test_merge_browser import live_merge_app  # noqa: F401
from tests.browser.test_music_search_browser import music_app, prepare_page  # noqa: F401
from tests.browser.test_playlist_browser import live_playlist_app  # noqa: F401
from tests.browser.test_road_trip_browser import live_road_trip_app, road_trip_template  # noqa: F401
from tests.template_support import web_templates
from tests.test_local_source_storage import snapshot
from yt_playlist.core import playback_curves
from yt_playlist.library.local_music import file_revision
from yt_playlist.repos import catalog_keys
from yt_playlist.web.music_player import MusicPlayer
from yt_playlist.web.routes.bridge import _curve_root

pytestmark = pytest.mark.browser


def assert_curve_after_cover(row):
    """The displayed background must start at the cover, including fallback tiles."""
    cover = row.locator('.art-track').first.bounding_box()
    edge = cover['x'] + cover['width'] - row.bounding_box()['x']
    expect(row).to_have_css('background-position', re.compile(r'100% 50%'))
    expect(row).to_have_css('background-repeat', re.compile('no-repeat'))
    size = row.evaluate('r => getComputedStyle(r).backgroundSize')
    start = re.match(r'calc\(100% - (\d+)px\) 100%', size)
    assert start and edge <= int(start[1]) <= edge + 1, (edge, size)


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_first_music_play_streams_into_an_open_list(installed_bridge):
    h = installed_bridge
    video = 'abcdefghijk'
    source = h.store.tracks.upsert_track(video, 'First song', 'Recording artist', 'Album', 521, 1)
    pid = h.store.playlists.upsert_playlist(h.main, 'PL_fixture', 'Mix', 1, 'h', 1)
    h.store.playlists.set_playlist_tracks(pid, [source])
    music = _music(h, f'?v={video}&audible=true')
    music.evaluate("""() => {
        const api = document.querySelector('ytmusic-player').playerApi;
        api.getPlayerResponse = () => ({videoDetails: {videoId: fixture.videoId, lengthSeconds: '521'}});
        api.getCurrentTime = () => video.currentTime;
    }""")
    view = h.context.new_page()
    origin = h.worker.evaluate('TC_CONFIG.appOrigin')
    with view.expect_response('**/playback/curves') as initial:
        view.goto(f'{origin}/playlist/{pid}')
    assert initial.value.json()['curves'] == {}
    view.wait_for_function('window.playbackStatus.isConnected()')
    view.evaluate("""() => {
        window.heard = [];
        window.packets = [];
        addEventListener('playback-levels', e => {
            for (const {levels} of e.detail) {
                packets.push(levels.length);
                heard.push(...levels.map(row => row[0]));
            }
        });
    }""")
    row = view.locator('#playlist-track-body tr').first
    expect(row).to_have_css('background-image', 'none')
    reads = []
    view.on('request', lambda req: reads.append(req) if req.url.endswith('/playback/curves') else None)
    music.evaluate('video.play()')
    _sample(h, music)
    expect(row).to_have_css('background-image', re.compile('data:image/svg'), timeout=3000)
    first = row.evaluate('row => getComputedStyle(row).backgroundImage')
    expect(row).not_to_have_css('background-image', first, timeout=3000)
    music.wait_for_function('video.currentTime >= 7.2')
    music.evaluate('video.pause()')
    view.wait_for_function('heard.includes(14)')
    assert not reads
    recording = h.store.tracks.recording_for_source(video)
    data = playback_curves.read_curve(_curve_root(h.store), recording)
    assert len(data) == 521 * 4
    assert view.evaluate('heard') == list(range(15))
    assert view.evaluate('packets') == [1] * 15
    assert all(x != 255 for x in data[:30])
    assert all(x == 255 for x in data[30:])


def test_vibe_excerpt_shares_uninterrupted_curve_capture(installed_bridge):
    h = installed_bridge
    video = 'abcdefghijk'
    h.store.tracks.upsert_track(video, 'First song', 'Recording artist', 'Album', 100, 1)
    recording = h.store.tracks.recording_for_source(video)
    root = _curve_root(h.store)
    page = _music(h, f'?v={video}&audible=true')
    tab = h.worker.evaluate("""async url => {
        const {id} = (await chrome.tabs.query({})).find(t => t.url === url);
        await chrome.scripting.executeScript({target: {tabId: id}, func: () => {
            const capture = HTMLMediaElement.prototype.captureStream;
            window.captured = [];
            HTMLMediaElement.prototype.captureStream = function () {
                const stream = capture.call(this);
                captured.push(...stream.getAudioTracks());
                return stream;
            };
        }});
        return id;
    }""", page.url)
    page.evaluate("""async () => {
        const api = document.querySelector('ytmusic-player').playerApi;
        api.getPlayerResponse = () => ({videoDetails: {videoId: fixture.videoId, lengthSeconds: '100'}});
        await video.play();
    }""")
    _sample(h, page)
    h.eventually(lambda: bool(playback_curves.read_curve(root, recording)))
    # Start a real ten-second Vibe recording on the already metered element.
    # Stop at decode so this check needs no packaged model or network access.
    outcome = h.worker.evaluate("""([tab, video]) => new Promise(resolve => {
        const port = chrome.tabs.connect(tab, {name: 'tc-audio-preview-capture'});
        port.onDisconnect.addListener(() => resolve('disconnected before decode'));
        port.onMessage.addListener(message => {
            if (message.error || message.type === 'analysing') {
                resolve(message.error || message.type);
                port.disconnect();
            }
        });
        port.postMessage({type: 'capture', id: 'overlap', video_id: video});
    })""", [tab, video])
    end = page.evaluate('video.currentTime')
    page.wait_for_function('end => video.currentTime >= end + 1.5', arg=end)

    def track_states():
        return h.worker.evaluate("""async tabId => (await chrome.scripting.executeScript({
            target: {tabId}, func: () => captured.map(track => track.readyState)
        }))[0].result""", tab)

    tracks = track_states()
    page.evaluate('video.pause()')
    h.eventually(lambda: 'live' not in track_states())
    data = playback_curves.read_curve(root, recording)
    gaps = [i for i in range(1, int(end * 2) + 2) if data[2*i] == 255]
    assert not gaps, (gaps, tracks, outcome)
    assert outcome == 'analysing'
    assert tracks == ['live']


def test_installed_extension_measures_only_verified_song_time(installed_bridge):
    h = installed_bridge
    video = 'abcdefghijk'
    h.store.tracks.upsert_track(video, 'First song', 'Recording artist', 'Album', 100, 1)
    recording = h.store.tracks.recording_for_source(video)
    root = _curve_root(h.store)
    page = _music(h, f'?v={video}&audible=true')
    # The fixture server returns whole WAV files without range support.
    # A local Blob gives the actual media element a seekable timeline.
    page.evaluate("""async () => {
        const api = document.querySelector('ytmusic-player').playerApi;
        api.getPlayerResponse = () => ({videoDetails: {videoId: fixture.videoId, lengthSeconds: '100'}});
        api.getCurrentTime = () => 40 + video.currentTime;
        video.src = URL.createObjectURL(await (await fetch(video.src)).blob());
        await video.play();
    }""")
    _sample(h, page)
    # Cross six boundaries and pause inside the next interval. Its partial
    # measurement arrives asynchronously, after the first one is on disk.
    page.wait_for_function('video.currentTime >= 3.2')
    page.evaluate('video.pause()')
    h.eventually(lambda: sum(x != 255 for x in playback_curves.read_curve(root, recording)[160:174]) == 14)
    data = playback_curves.read_curve(root, recording)
    assert len(data) == 400
    heard = [i for i, value in enumerate(data[::2]) if value != 255]
    assert heard == list(range(80, 87))
    assert any(0 < data[2*i] <= data[2*i+1] < 255 for i in heard)
    assert page.evaluate('video.paused')
    page.evaluate("""async () => {
        video.currentTime = 20;
        await video.play();
    }""")
    assert page.evaluate('video.currentTime') >= 20
    _sample(h, page)
    page.wait_for_function('video.currentTime > 21.5')
    page.evaluate('video.pause()')
    h.eventually(lambda: any(x != 255 for x in playback_curves.read_curve(root, recording)[240:]))
    resumed = playback_curves.read_curve(root, recording)
    assert resumed[:174] == data[:174]
    assert resumed[174:240] == bytes([255] * 66)


def write_pulses(path, rate):
    with wave.open(str(path), 'wb') as wav:
        wav.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
        # Half a second of a square wave, then half a second of digital silence.
        pulse = ((b'\x00\x40' * 8 + b'\x00\xc0' * 8) * (rate // 32 + 1))[:rate]
        wav.writeframes((pulse + bytes(rate)) * 60)


def assert_pulses(data):
    for offset in range(0, 12, 4):
        loud, peak, quiet, quiet_peak = data[offset:offset+4]
        assert loud == pytest.approx(229, abs=1), list(data[:12])
        assert peak == 229
        assert (quiet, quiet_peak) == (0, 0), list(data[:12])


def playlist_pulses(store, tmp_path):
    music = snapshot(tmp_path)
    music['folders'][str(tmp_path)]['indexed'] = True
    for i, rate in enumerate((8000, 44100)):
        path = tmp_path / f'{i}.wav'
        write_pulses(path, rate)
        music['files'][f'local-file-{i}'].update(duration=60, revision=file_revision(path.stat()))
    store.tracks.publish_local_music(music, 10)
    return store.conn.execute(
        "SELECT id,recording_id FROM track_sources WHERE local_id IN ('local-file-0','local-file-1') "
        "ORDER BY local_id").fetchall()


@pytest.mark.parametrize('advance', ['next', 'row', 'ended'])
def test_local_file_switch_measures_from_the_beginning(live_playlist_app, tmp_path, page, advance):
    store, pid, base = (live_playlist_app[k] for k in ('store', 'pid', 'base'))
    (a, first), (b, second) = playlist_pulses(store, tmp_path)
    store.playlists.set_playlist_tracks(pid, [a, b])
    page.goto(f'{base}/playlist/{pid}')
    page.wait_for_function('window.playbackStatus.isConnected()')
    rows = page.locator('#playlist-track-body tr')
    rows.first.locator('.pl-play').click()
    expect(rows.first).to_have_css('background-image', re.compile('spark'))
    if advance == 'next':
        page.locator('.global-now-playing').get_by_role('button', name='Next / skip', exact=True).click()
    elif advance == 'row':
        rows.last.locator('.pl-play').click()
    else:
        page.locator('audio').evaluate('audio => audio.currentTime = audio.duration - .5')
    expect(rows.last).to_have_css('background-image', re.compile('spark'))
    expect(page.locator('audio')).to_have_count(1)
    page.wait_for_function("document.querySelector('audio').currentTime > 3.2")
    root = _curve_root(store)
    assert playback_curves.read_curve(root, first)[0] != 255
    assert_pulses(playback_curves.read_curve(root, second))
    expect(rows.first).not_to_have_css('background-image', re.compile('spark'))


@pytest.mark.parametrize('partial', [False, True])
def test_late_playlist_curve_preserves_previous_song(live_playlist_app, page, partial):
    store, pid, base = (live_playlist_app[k] for k in ('store', 'pid', 'base'))
    root = _curve_root(store)
    first, second = (store.tracks.recording_for_source(v) for v in ('v0', 'v1'))
    if partial:
        playback_curves.add_levels(root, first, [(0, .25, .5), (4, .25, .5)], bucket_count=8)
    playback_curves.add_levels(root, second, [(6, .25, .5)], bucket_count=8)
    held = []
    page.route('**/playback/curves', lambda route: held.append(route))
    with page.expect_request('**/playback/curves'):
        page.goto(f'{base}/playlist/{pid}')
    reply = held[0].fetch()
    assert reply.ok
    rows = page.locator('#playlist-track-body tr')
    for recording in (first, second):
        levels, resized = playback_curves.add_levels(root, recording, [(0, 0, 0)], bucket_count=8)
        page.evaluate("""sample => dispatchEvent(new CustomEvent('playback-levels', {detail: [sample]}))""",
                      dict(recording_id=recording, play_id=str(recording), bucket_count=8, levels=levels, base=resized))
    expect(rows.first).to_have_css('background-image', re.compile('M0%2059H1'))
    held[0].fulfill(response=reply)
    # Seeing the second song's saved interval proves the delayed read was applied.
    expect(rows.last).to_have_css('background-image', re.compile(r'M6%20\d+H7'))
    expect(rows.first).to_have_css('background-image', re.compile('M0%2059H1'))
    if partial:
        expect(rows.first).to_have_css('background-image', re.compile(r'M4%20\d+H5'))


def seed_row_curve(store, recording, length):
    playback_curves.add_levels(_curve_root(store), recording,
                              [(i, .25, .5) for i in range(length)], bucket_count=120)


def assert_row_curve(row, title, length):
    row.scroll_into_view_if_needed()
    expect(row).to_contain_text(title)
    expect(row).to_have_css('background-image', re.compile(rf'M0%20\d+H{length}%22'))


def test_draft_recording_curves(live_road_trip_app, tmp_path, page):
    base, store = live_road_trip_app
    locals_ = playlist_pulses(store, tmp_path)
    rid = store.road_trip.save_road_trip_recipe(None, 'Existing draft', 100, [], [], 40, 1000)
    state = road_trip_support.start_draft(store, store.road_trip.get_road_trip_recipe(rid), 1000, seed=1)
    road_trip_support.finish_draft(state, store, 1000)
    state['revision'] = uuid4().hex
    store.road_trip.save_road_trip_draft(rid, state, 1000)
    for i, (_, recording) in enumerate(locals_):
        seed_row_curve(store, recording, 100 + i)
    page.goto(base + '/road_trip')
    for i, (_, recording) in enumerate(locals_):
        assert_row_curve(page.locator(f'.rt-row[data-curve-recording="{recording}"]'), f'Song {i}', 100 + i)


def test_merge_recording_curves_and_saved_playlist_title(live_merge_app, tmp_path, page):
    store, base, ids = (live_merge_app[k] for k in ('store', 'base', 'ids'))
    a, b = map(int, ids.split(','))
    locals_ = playlist_pulses(store, tmp_path)
    source = store.tracks.metadata_for_video('v1')['track_id']
    original = store.tracks.recording_for_source('v1')
    store.tracks.upsert_track('other', 'Recorded Version', 'Third Artist', None, 243, 1)
    saved = store.tracks.recording_for_source('other')
    for pid, (local, _) in zip((a, b), locals_):
        store.playlists.set_playlist_tracks(pid, [source, local])
    entries = store.playlists.device_playlist(b)['entries']
    entries[0]['recording_id'] = saved
    store.playlists.replace_device_playlist(b, [
        (e['id'], e['track_source_id'], e['recording_id'], e['recording_reference']) for e in entries])
    expected = [(original, 'Alpha Song', 46), (saved, 'Recorded Version', 64),
                (locals_[0][1], 'Song 0', 70), (locals_[1][1], 'Song 1', 80)]
    for recording, _, length in expected:
        seed_row_curve(store, recording, length)
    page.goto(f'{base}/playlist/{b}')
    row = page.locator(f'#playlist-track-body tr[data-recording-id="{saved}"]')
    assert_row_curve(row, 'Recorded Version', 64)
    expect(row.locator('.ptitle')).to_have_attribute('href', f'/track/recording/{saved}')
    artist = store.conn.execute("SELECT id FROM artists WHERE name='Third Artist'").fetchone()[0]
    expect(row.get_by_role('link', name='Third Artist')).to_have_attribute('href', re.compile(f'artist_id={artist}$'))
    page.goto(f'{base}/merge?ids={ids}')
    for recording, title, length in expected:
        assert_row_curve(page.locator(f'#merge-body tr[data-curve-recording="{recording}"]'), title, length)


@pytest.mark.parametrize('rate', [8000, 44100, 48000])
def test_extension_separates_half_second_pulses(installed_bridge, tmp_path, rate):
    h = installed_bridge
    video = 'abcdefghijk'
    h.store.tracks.upsert_track(video, 'Pulses', 'Recording artist', 'Album', 60, 1)
    recording = h.store.tracks.recording_for_source(video)
    root = _curve_root(h.store)
    path = tmp_path / 'pulses.wav'
    write_pulses(path, rate)
    page = _music(h, f'?v={video}&audible=true')
    page.route('**/pulses.wav', lambda route: route.fulfill(path=path, content_type='audio/wav'))
    page.evaluate("""async () => {
        const api = document.querySelector('ytmusic-player').playerApi;
        api.getPlayerResponse = () => ({videoDetails: {videoId: fixture.videoId, lengthSeconds: '60'}});
        api.getCurrentTime = () => video.currentTime;
        video.src = '/pulses.wav';
        await video.play();
    }""")
    page.wait_for_function('video.currentTime > 3.2')
    page.evaluate('video.pause()')
    h.eventually(lambda: playback_curves.read_curve(root, recording)[12:13] not in (b'', b'\xff'))
    assert_pulses(playback_curves.read_curve(root, recording))


@pytest.mark.parametrize('rate', [8000, 44100, 48000])
def test_local_playback_paints_playlist_and_local_rows(live_playlist_app, tmp_path, page, rate):
    case = live_playlist_app
    store, pid, base = (case[key] for key in ('store', 'pid', 'base'))
    music = snapshot(tmp_path)
    music['folders'][str(tmp_path)]['indexed'] = True
    path = tmp_path / '0.wav'
    write_pulses(path, rate)
    music['files']['local-file-0'].update(duration=60, revision=file_revision(path.stat()))
    store.tracks.publish_local_music(music, 10)
    local = store.conn.execute("SELECT id FROM track_sources WHERE local_id='local-file-0'").fetchone()[0]
    store.playlists.set_playlist_tracks(pid, [local, store.tracks.metadata_for_video('v0')['track_id']])
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(f'{base}/playlist/{pid}')
    rows = page.locator('#playlist-track-body tr')
    expect(rows).to_have_count(2)
    first = rows.first
    expect(first).to_have_css('background-image', 'none')
    height = first.bounding_box()['height']
    page.wait_for_function('window.playbackStatus.isConnected()')
    reads = []
    page.on('request', lambda req: reads.append(req) if req.url.endswith('/playback/curves') else None)
    first.locator('.pl-play').click()
    expect(first).to_have_css('background-image', re.compile('data:image/svg'), timeout=3000)
    expect(first).to_have_css('background-image', re.compile('spark'))
    label = '.track-cell--text'
    expect(first.locator(label).first).not_to_have_css('text-shadow', 'none')
    expect(rows.last.locator(label).first).to_have_css('text-shadow', 'none')
    page.wait_for_function("document.querySelector('audio').currentTime > 3.2")
    expect(rows.last).to_have_css('background-image', 'none')
    assert not reads
    recording = store.tracks.recording_for_source('local-file-0')
    curve_bytes = playback_curves.read_curve(_curve_root(store), recording)
    assert len(curve_bytes) == 60 * 4
    assert_pulses(curve_bytes)
    page.reload()
    page.wait_for_function("""() => getComputedStyle(document.querySelector('#playlist-track-body tr'))
        .backgroundImage.includes('data:image/svg')""")
    assert first.bounding_box()['height'] == pytest.approx(height, abs=.01)
    expect(first).not_to_have_css('background-image', re.compile('spark'))
    assert_curve_after_cover(first)
    expect(first.locator(label).first).not_to_have_css('text-shadow', 'none')
    expect(rows.last).to_have_css('background-image', 'none')
    assert first.locator('td').count() == 11
    page.get_by_role('button', name='Select tracks', exact=True).click()
    first.locator('.playlist-row-select').check()
    expect(first.locator('.playlist-row-select')).to_be_checked()
    assert_curve_after_cover(first)
    page.evaluate("""() => {
        const body = document.querySelector('#playlist-track-body');
        const copy = body.rows[0].cloneNode(true);
        copy.removeAttribute('style');
        body.appendChild(copy);
    }""")
    expect(rows).to_have_count(3)
    curve = first.evaluate("row => getComputedStyle(row).backgroundImage")
    expect(rows.last).to_have_css('background-image', curve)
    assert page.goto(f'{base}/library/local').ok
    expect(page.locator(f'tr[data-curve-recording="{recording}"]')).to_have_css('background-image', curve)
    assert_curve_after_cover(page.locator(f'tr[data-curve-recording="{recording}"]'))
    expect(page.locator('.global-now-playing [style*="data:image/svg"]')).to_have_count(0)


def test_replay_brightens_only_newly_heard_buckets(live_playlist_app, tmp_path, page):
    store, pid, base = (live_playlist_app[key] for key in ('store', 'pid', 'base'))
    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    local = store.conn.execute("SELECT id FROM track_sources WHERE local_id='local-file-0'").fetchone()[0]
    store.playlists.set_playlist_tracks(pid, [local])
    recording = store.tracks.recording_for_source('local-file-0')
    playback_curves.add_levels(_curve_root(store), recording, [(10, .25, .5), (80, .25, .5)], bucket_count=100)
    page.goto(f'{base}/playlist/{pid}')
    row = page.locator('#playlist-track-body tr')
    expect(row).to_have_css('background-image', re.compile('data:image/svg'))
    page.wait_for_function('window.playbackStatus.isConnected()')
    page.evaluate("""() => {
        window.opacityAt = async indices => {
            const row = document.querySelector('#playlist-track-body tr');
            const image = new Image();
            image.src = getComputedStyle(row).backgroundImage.slice(5, -2);
            await image.decode();
            const canvas = document.createElement('canvas');
            canvas.width = image.width;
            canvas.height = image.height;
            const ctx = canvas.getContext('2d');
            const sample = () => {
                ctx.clearRect(0, 0, image.width, image.height);
                ctx.drawImage(image, 0, 0);
                return indices.map(i => Math.max(...ctx.getImageData(i * 12 + 6, 0, 1, image.height)
                    .data.filter((_, j) => j % 4 === 3)));
            };
            return sample();
        };
    }""")
    old, gap, end = page.evaluate('opacityAt([10, 50, 80])')
    assert old == end and old > gap == 0
    assert 'curveFill' not in row.evaluate('r => decodeURIComponent(getComputedStyle(r).backgroundImage)')
    for play, index, brighter in [('first', 10, [True, False]), ('first', 80, [True, True]),
                                  ('second', 80, [False, True])]:
        before = row.evaluate('row => getComputedStyle(row).backgroundImage')
        page.evaluate("""([play, index]) => window.playbackStatus.sendLocalLevels(
            'local-file-0', play, 100, [[index, .25, .5]])""", [play, index])
        expect(row).not_to_have_css('background-image', before)
        # A seek or a fresh play must not sweep across skipped or saved audio.
        expect(row).to_have_css('background-image', re.compile('spark'))
        expect(row).not_to_have_css('background-image', re.compile('animate'))
        first, gap, last = page.evaluate('opacityAt([10, 50, 80])')
        assert gap == 0
        assert [first > old, last > old] == brighter
        groups = row.evaluate("""r => {
            const url = getComputedStyle(r).backgroundImage.slice(5, -2);
            const svg = new DOMParser().parseFromString(decodeURIComponent(url.split(',')[1]), 'image/svg+xml');
            return Array.from(svg.querySelectorAll('g[opacity]'), g => ({
                opacity: g.getAttribute('opacity'),
                shaded: g.querySelectorAll('path[fill^="url(#curveFill)"]').length,
                stroked: g.querySelectorAll('path[fill="none"]').length,
            }));
        }""")
        assert any(g['opacity'] == '0.62' and g['shaded'] == 1 and g['stroked'] == 1 for g in groups)
        assert all(g['shaded'] == 0 and g['stroked'] == 1 for g in groups if g['opacity'] == '0.3')


def test_merged_history_survives_resized_replay_and_next(live_playlist_app, page):
    store, pid, base = (live_playlist_app[key] for key in ('store', 'pid', 'base'))
    current = store.tracks.recording_for_source('v0')
    following = store.tracks.recording_for_source('v1')
    store.tracks.upsert_track('earlier-id', 'Before merge', 'Artist')
    previous = store.tracks.recording_for_source('earlier-id')
    root = _curve_root(store)
    playback_curves.add_levels(root, previous, [(4, .25, .5)], bucket_count=6)
    with store.conn:
        catalog_keys.redirect(store.conn, previous, current, 'test', '{}')
    page.goto(f'{base}/playlist/{pid}')
    row = page.locator('#playlist-track-body tr[data-vid="v0"]')
    expect(row).to_have_css('background-image', re.compile(r'M4%20\d+H5'))
    for play, recording, size, index in [
        ('first', current, 6, 2), ('replay', current, 12, 0), ('next', following, 12, 0)
    ]:
        levels, resized = playback_curves.add_levels(root, recording, [(index, 0, 0)], bucket_count=size)
        page.evaluate("""sample => dispatchEvent(new CustomEvent('playback-levels', {detail: [sample]}))""",
                      dict(recording_id=recording, play_id=play, bucket_count=size, levels=levels, base=resized))
        if play != 'first':
            expect(row).to_have_css('background-image', re.compile(r'M8%20\d+H10'))
            expect(row).to_have_css('background-image', re.compile(r'M4%2059H6'))
            expect(row).to_have_css('background-image', re.compile(r'M0%2059H1'))
    expect(row).not_to_have_css('background-image', re.compile('spark'))


def test_curve_draws_steps_and_a_live_spark_with_equal_peaks(live_playlist_app, tmp_path, page):
    store, pid, base = (live_playlist_app[key] for key in ('store', 'pid', 'base'))
    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    local = store.conn.execute("SELECT id FROM track_sources WHERE local_id='local-file-0'").fetchone()[0]
    store.playlists.set_playlist_tracks(pid, [local])
    page.goto(f'{base}/playlist/{pid}')
    page.wait_for_function('window.playbackStatus.isConnected()')
    row = page.locator('#playlist-track-body tr')
    page.evaluate("""() => playbackStatus.sendLocalLevels(
        'local-file-0', 'sample', 10, [[0, .04, 1], [1, .02, 1], [2, .10, 1]])""")
    expect(row).to_have_css('background-image', re.compile('data:image/svg'))

    def trace():
        return row.evaluate("""el => {
            const url = getComputedStyle(el).backgroundImage.slice(5, -2);
            const svg = new DOMParser().parseFromString(decodeURIComponent(url.split(',')[1]), 'image/svg+xml');
            const spark = svg.querySelector('#spark');
            return [svg.querySelector('path[stroke]').getAttribute('d'),
                    spark?.getAttribute('transform'),
                    Array.from(svg.querySelectorAll('animateTransform'), el =>
                        [el.parentNode.id, el.getAttribute('from'), el.getAttribute('to')])];
        }""")

    before, position, animations = trace()
    assert position.startswith('translate(360 ') and animations == []
    previous = position.removeprefix('translate(').removesuffix(')')
    page.evaluate("""() => playbackStatus.sendLocalLevels(
        'local-file-0', 'sample', 10, [[3, .13, 1]])""")
    expect(row).to_have_css('background-image', re.compile('animateTransform'))
    after, position, animations = trace()
    assert after.startswith(before) and re.fullmatch(r'M0 [0-9]+(H[0-9]+V[0-9]+){3}H4', after)
    target = position.removeprefix('translate(').removesuffix(')')
    assert target.startswith('480 ') and animations == [['spark', previous, target]]
    previous_y = float(previous.split()[1])
    raw_y = int(after.rsplit('V', 1)[1].split('H')[0])
    # A 30% rise in power at equal peaks should be visible even on a loud track.
    # The usable plot extends from y=59 (silence) to y=5.
    assert before.endswith('V32H3')
    assert raw_y == 25
    assert raw_y < float(target.split()[1]) < previous_y
    assert float(target.split()[1]) == pytest.approx((3 * previous_y + raw_y) / 4)
    # The step is complete in every frame. Only the blue light glides.
    frames = row.evaluate("""async el => {
        const image = new Image();
        image.src = getComputedStyle(el).backgroundImage.slice(5, -2);
        await image.decode();
        const canvas = document.createElement('canvas');
        canvas.width = image.width;
        canvas.height = image.height;
        const ctx = canvas.getContext('2d');
        const frames = [];
        for (const delay of [0, 250, 350]) {
            await new Promise(resolve => setTimeout(resolve, delay));
            ctx.clearRect(0, 0, image.width, image.height);
            ctx.drawImage(image, 0, 0);
            const alpha = x => ctx.getImageData(x, 0, 1, image.height).data.filter((_, i) => i % 4 === 3);
            const pixels = ctx.getImageData(0, 0, image.width, image.height).data;
            let spark = -1, blue = false;
            for (let i = 3; i < pixels.length; i += 4)
                if (pixels[i] > 245) {
                    spark = Math.max(spark, (i >> 2) % image.width);
                    blue ||= pixels[i - 1] > pixels[i - 3] + 80;
                }
            frames.push([alpha(300).findIndex(a => a > 40), alpha(450).findIndex(a => a > 40), spark, blue]);
        }
        return frames;
    }""")
    left, right = frames[0][:2]
    assert 0 <= right < left < 64
    assert all(frame[:2] == [left, right] for frame in frames)
    assert 359 <= frames[0][2] < frames[1][2] < frames[2][2] <= 482, frames
    assert frames[2][2] >= 479
    assert all(frame[3] for frame in frames)
    expect(row).not_to_have_css('background-image', re.compile('spark'))
    assert trace() == [after, None, []]


def test_on_air_loads_saved_curves_and_follows_replaced_tracks(live_app, store, page, request):
    # Use the full application so Home and the playback endpoints run together.
    with _radio_ui_session(None, live_app, store, page, open_radio=False) as radio:
        for recording in (1, 2, 3):
            levels = []
            for i in range(100 if recording < 3 else 45):
                if recording == 2 and 25 <= i < 45:
                    continue
                peak = ((i * recording * 7) % 19 + 1) / 20
                levels.append((i, peak ** 2 / 4, peak))
            playback_curves.add_levels(_curve_root(store), recording, levels, bucket_count=100)
        radio.state = {**radio.ready, 'history_count': 3, 'history': radio.tracks[:3], 'position': 2}
        radio.playlist = web_templates().get_template('_partials/radio_playlist.html').render(
            session=radio.state, tracks=radio.tracks)
        page.goto(live_app + '/#radio')
        rows = page.locator('.radio-history tr')
        expect(rows).to_have_count(3)
        for history in rows.all():
            expect(history).to_have_css('background-image', re.compile('data:image/svg'))
        page.locator('.radio-history').screenshot(
            path=Path(request.config.getoption('output')) / 'on-air-curves.png')
        proposal = page.locator('.radio-proposed-track[data-video-id="radio1"]').first
        expect(proposal).to_have_css('background-image', re.compile('data:image/svg'))
        history = rows.first
        history.evaluate("row => row.dataset.recordingId = '4'")
        expect(history).not_to_have_css('background-image', re.compile('data:image/svg'))
        history.evaluate("row => row.dataset.recordingId = '2'")
        expect(history).to_have_css('background-image', re.compile('data:image/svg'))
        page.reload()
        expect(page.locator('.radio-history tr.has-playback-curve')).to_have_count(3)


@pytest.mark.parametrize('failure', ['unavailable', 'timeout'])
def test_on_air_recovers_visible_history_after_missed_read(live_app, store, page, failure):
    with _radio_ui_session(None, live_app, store, page, open_radio=False) as radio:
        for recording in (1, 2, 3):
            playback_curves.add_levels(_curve_root(store), recording, [(5, .25, .5)], bucket_count=20)
        radio.state = {**radio.ready, 'history_count': 3, 'history': radio.tracks[:3], 'position': 2}
        radio.playlist = web_templates().get_template('_partials/radio_playlist.html').render(
            session=radio.state, tracks=radio.tracks)
        page.goto(live_app + '/#radio')
        rows = page.locator('.radio-history tr.has-playback-curve')
        expect(rows).to_have_count(3)
        # Isolate a single read from the initial socket connection.
        reads = []

        def interrupt(route):
            reads.append(route.request.post_data_json)
            if len(reads) > 1:
                route.continue_()
            elif failure == 'unavailable':
                route.fulfill(status=503)

        page.route('**/playback/curves', interrupt)
        page.locator('.radio-history tr').evaluate_all("""rows => {
            for (const row of rows) row.replaceWith(row.cloneNode(true));
            for (const row of document.querySelectorAll('.radio-history tr')) {
                row.classList.remove('has-playback-curve');
                row.style.removeProperty('--playback-curve');
            }
        }""")
        expect(rows).to_have_count(0)
        expect(rows).to_have_count(3, timeout=8000)
        assert len(reads) == 2 and set(reads[0]) == set(reads[1]) == {1, 2, 3}


def test_on_air_replacement_draws_first_sample_before_saved_curve_arrives(live_app, store, page):
    page.set_viewport_size({'width': 1650, 'height': 960})
    page.clock.install()
    with _radio_ui_session(None, live_app, store, page, open_radio=False) as radio:
        template = web_templates().get_template('_partials/radio_playlist.html')
        radio.state = {**radio.ready, 'history': radio.tracks[:1]}
        radio.playlist = template.render(session=radio.state, tracks=radio.tracks)
        pending = []
        page.route('**/playback/curves', lambda route: pending.append(route))
        page.goto(live_app + '/#radio')
        rows = page.locator('.radio-history tr')
        expect(rows).to_have_count(1)
        page.clock.pause_at(time.time() + 5)
        # The extension has already measured the new song while the history
        # still ends with the previous one. Do not send a second sample.
        page.evaluate("""() => dispatchEvent(new CustomEvent('playback-levels', {detail: [{
            recording_id: 2, play_id: 'next', bucket_count: 876, levels: [[46, 225, 240]]
        }]}))""")
        state = {**radio.ready, 'history_count': 2, 'history': radio.tracks[:2], 'position': 1}
        radio.playlist = template.render(session=state, tracks=radio.tracks)
        radio.state = state
        page.clock.run_for(350)
        expect(rows).to_have_count(2)
        expect(rows.last).to_have_css('background-image', re.compile('spark'))
        assert_curve_after_cover(rows.last)
        # At 23 seconds the unscaled light used to be behind the cover.
        # Compare the rendered pixels at its new position, not just the SVG.
        row = rows.last
        expect(row).to_have_css('opacity', '1')
        box = row.bounding_box()
        art = row.locator('.art-track').bounding_box()
        start = art['x'] + art['width'] - box['x']
        tip = round(start + (box['width'] - start) * 47 / 876)
        shown = Image.open(BytesIO(row.screenshot(animations='disabled')))
        curve = row.evaluate("""r => {
            const curve = r.style.getPropertyValue('--playback-curve');
            r.style.setProperty('--playback-curve', 'none');
            return curve;
        }""")
        hidden = Image.open(BytesIO(row.screenshot(animations='disabled')))
        row.evaluate("(r, curve) => r.style.setProperty('--playback-curve', curve)", curve)
        difference = ImageChops.difference(shown, hidden).crop((tip - 3, 0, tip + 4, shown.height))
        assert max(channel[1] for channel in difference.getextrema()) > 80
        expect(rows.first).not_to_have_css('background-image', re.compile('data:image/svg'))
        expect(rows.last.locator('.ptitle')).not_to_have_css('text-shadow', 'none')
        expect(rows.first.locator('.ptitle')).to_have_css('text-shadow', 'none')
        assert pending
        page.unroute('**/playback/curves')
        for route in pending:
            route.fulfill(json={'videos': {}, 'curves': {}})
        page.clock.run_for(1250)
        expect(rows.last).not_to_have_css('background-image', re.compile('spark'))
        expect(rows.last).to_have_css('background-image', re.compile('data:image/svg'))


def test_song_curve_follows_artist_and_album_navigation(live_artist_app, page):
    base, store = live_artist_app['base'], live_artist_app['store']
    recording = store.tracks.recording_for_source('v1')
    playback_curves.add_levels(_curve_root(store), recording, [(20, .04, .3)], bucket_count=100)
    page.goto(base + '/artist?name=Artist%20X')
    song = page.locator('.artist-tracks-table tr').filter(has_text='SongA')
    song.scroll_into_view_if_needed()
    expect(song).to_have_css('background-image', re.compile('data:image/svg'))
    assert_curve_after_cover(song)
    song.get_by_role('link', name='The Album').click()
    album_song = page.locator('.track-table tr[data-vid="v1"]').first
    album_song.scroll_into_view_if_needed()
    expect(album_song).to_have_css('background-image', re.compile('data:image/svg'))
    assert_curve_after_cover(album_song)
    expect(page.locator('.track-table tr[data-vid="v2"].has-playback-curve')).to_have_count(0)


@pytest.mark.parametrize('interrupted', [False, True])
def test_search_first_play_draws_live_curve_without_switching_tabs(music_app, store, page, monkeypatch, interrupted):
    base, _ = music_app
    errors = prepare_page(page, 1440, mock_song=False)
    # Keep the real search and catalog registration, substituting only the player.
    monkeypatch.setattr(MusicPlayer, 'play', AsyncMock(return_value={'status': 'playing'}))
    page.goto(base + '/playlists')
    page.wait_for_function('window.playbackStatus.isConnected()')
    page.keyboard.press('Control+k')
    dialog = page.locator('#music-search')
    dialog.get_by_role('searchbox', name='Search music').fill('favorite')
    with page.expect_response('**/playback/curves') as first:
        dialog.get_by_role('tab', name='YouTube Music', exact=True).click()
    assert first.value.request.post_data_json == ['video:exact-song']
    assert first.value.json()['videos'] == {}
    row = dialog.locator('.music-search-song[data-video-id="exact-song"]')
    expect(row).to_have_css('background-image', 'none')
    with page.expect_response('**/search/songs/play') as played:
        row.get_by_role('button', name='Play A favorite song', exact=True).click()
    assert played.value.json()['status'] == 'playing'
    recording = store.tracks.recording_for_source('exact-song')
    assert recording
    reads = []
    page.on('request', lambda req: reads.append(req.post_data_json) if req.url.endswith('/playback/curves') else None)
    if interrupted:
        page.route('**/playback/curves', lambda route: route.fulfill(status=503), times=1)
    # No saved curve. Both updates arrive before the lookup can finish.
    page.evaluate("""id => {
        window.sampleLevel = index => dispatchEvent(new CustomEvent('playback-levels', {detail: [{
            recording_id: id, play_id: 'first', bucket_count: 60, levels: [[index, 182, 220]]
        }]}));
        sampleLevel(0);
        sampleLevel(1);
    }""", recording)
    expect(row).to_have_css('background-image', re.compile('spark'))
    expect(row).to_have_css('background-image', re.compile(r'M0%20\d+H2'))
    page.evaluate('sampleLevel(2)')
    expect(row).to_have_css('background-image', re.compile(r'M0%20\d+H3'))
    assert reads == [['video:exact-song']] * (2 if interrupted else 1)
    assert not errors


def test_search_resolves_video_only_results(music_app, store, page):
    base, _ = music_app
    store.tracks.upsert_track('exact-song', 'A favorite song', 'Favorite artist')
    recording = store.tracks.recording_for_source('exact-song')
    playback_curves.add_levels(_curve_root(store), recording, [(10, .09, .5)], bucket_count=100)
    errors = prepare_page(page, 1440, mock_song=False)
    page.goto(base + '/playlists')
    page.keyboard.press('Control+k')
    page.get_by_role('searchbox', name='Search music').fill('favorite')
    dialog = page.locator('#music-search')
    expect(dialog.locator('[data-library-video="exact-song"]')).to_have_css(
        'background-image', re.compile('data:image/svg'))
    dialog.get_by_role('tab', name='YouTube Music', exact=True).click()
    expect(dialog.locator('.music-search-song[data-video-id="exact-song"]')).to_have_css(
        'background-image', re.compile('data:image/svg'))
    assert not errors


def test_live_recording_id_updates_substituted_row_curve(music_app, store, page):
    base, _ = music_app
    account = store.accounts.get_accounts()[0].id
    queued_src = store.tracks.upsert_track('queued-song', 'Queued Song', 'Artist', duration_s=180, available=True)
    store.tracks.upsert_track('alt-song', 'Alt Upload', 'Other Artist', duration_s=180, available=True)
    actual_rec = store.tracks.recording_for_source('alt-song')
    pid = store.playlists.upsert_playlist(account, 'PL_SUB', 'Sub Mix', 1, 'h', account)
    store.playlists.set_playlist_tracks(pid, [queued_src])
    errors = prepare_page(page, 1440, mock_song=False)
    page.goto(f'{base}/playlist/{pid}')
    row = page.locator('#playlist-track-body tr').first
    expect(row).to_have_css('background-image', 'none')
    row.evaluate('(el, id) => { el.dataset.liveRecordingId = String(id); }', actual_rec)
    page.evaluate("""id => {
        dispatchEvent(new CustomEvent('playback-levels', {detail: [{
            recording_id: id, play_id: 'sub-play', bucket_count: 60, levels: [[0, 182, 220], [1, 190, 225]],
        }]}));
    }""", actual_rec)
    expect(row).to_have_css('background-image', re.compile('spark'))
    expect(row).to_have_css('background-image', re.compile(r'M0%20\d+H1V\d+H2'))
    assert not errors
