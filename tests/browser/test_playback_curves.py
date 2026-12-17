"""Real media capture, extension transport and track list backgrounds."""
import re
import wave
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser.radio_ui_support import _radio_ui_session
from tests.browser.test_artist_album_browser import live_artist_app  # noqa: F401
from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music, _sample  # noqa: F401
from tests.browser.test_music_search_browser import music_app, prepare_page  # noqa: F401
from tests.browser.test_playlist_browser import live_playlist_app  # noqa: F401
from tests.template_support import web_templates
from tests.test_local_source_storage import snapshot
from yt_playlist.core import playback_curves
from yt_playlist.library.local_music import file_revision
from yt_playlist.web.routes.bridge import _curve_root

pytestmark = pytest.mark.browser


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_first_music_play_streams_into_an_open_list(installed_bridge):
    h = installed_bridge
    video = 'abcdefghijk'
    source = h.store.tracks.upsert_track(video, 'First song', 'Recording artist', 'Album', 100, 1)
    pid = h.store.playlists.upsert_playlist(h.main, 'PL_fixture', 'Mix', 1, 'h', 1)
    h.store.playlists.set_playlist_tracks(pid, [source])
    music = _music(h, f'?v={video}&audible=true')
    music.evaluate("""() => {
        const api = document.querySelector('ytmusic-player').playerApi;
        api.getPlayerResponse = () => ({videoDetails: {videoId: fixture.videoId, lengthSeconds: '100'}});
        api.getCurrentTime = () => video.currentTime;
    }""")
    view = h.context.new_page()
    origin = h.worker.evaluate('TC_CONFIG.appOrigin')
    with view.expect_response('**/playback/curves') as initial:
        view.goto(f'{origin}/playlist/{pid}')
    assert initial.value.json()['curves'] == {}
    view.wait_for_function('window.playbackStatus.isConnected()')
    row = view.locator('#playlist-track-body tr').first
    expect(row).to_have_css('background-image', 'none')
    reads = []
    view.on('request', lambda req: reads.append(req) if req.url.endswith('/playback/curves') else None)
    music.evaluate('video.play()')
    _sample(h, music)
    expect(row).to_have_css('background-image', re.compile('data:image/png'), timeout=3000)
    first = row.evaluate('row => getComputedStyle(row).backgroundImage')
    expect(row).not_to_have_css('background-image', first, timeout=3000)
    music.wait_for_function('video.currentTime >= 7')
    music.evaluate('video.pause()')
    assert not reads
    recording = h.store.tracks.recording_for_source(video)
    data = playback_curves.read_curve(_curve_root(h.store), recording)
    assert all(data[2 * i] != 255 for i in range(1, 7))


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
    page.wait_for_function('video.currentTime > 1.5')
    page.evaluate('video.pause()')
    h.eventually(lambda: bool(playback_curves.measured_curves(root, [recording])))
    data = playback_curves.read_curve(root, recording)
    heard = [i for i in range(100) if data[2*i] != 255]
    assert min(heard) >= 40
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
    h.eventually(lambda: any(x != 255 for x in playback_curves.read_curve(root, recording)[120:]))
    resumed = playback_curves.read_curve(root, recording)
    assert resumed[:100] == data[:100]
    assert resumed[100:120] == bytes([255] * 20)


def test_local_playback_paints_playlist_and_local_rows(live_playlist_app, tmp_path, page):
    case = live_playlist_app
    store, pid, base = (case[key] for key in ('store', 'pid', 'base'))
    music = snapshot(tmp_path)
    music['folders'][str(tmp_path)]['indexed'] = True
    path = tmp_path / '0.wav'
    with wave.open(str(path), 'wb') as wav:
        wav.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        wav.writeframes((b'\x00\x40' * 8 + b'\x00\xc0' * 8) * (500 * 60))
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
    expect(first).to_have_css('background-image', re.compile('data:image/png'), timeout=3000)
    initial = first.evaluate("row => getComputedStyle(row).backgroundImage")
    expect(first).not_to_have_css('background-image', initial, timeout=3000)
    expect(rows.last).to_have_css('background-image', 'none')
    assert not reads
    recording = store.tracks.recording_for_source('local-file-0')
    curve_bytes = playback_curves.read_curve(_curve_root(store), recording)
    assert any(0 < curve_bytes[i] <= curve_bytes[i+1] < 255 for i in range(0, 200, 2))
    page.reload()
    page.wait_for_function("""() => getComputedStyle(document.querySelector('#playlist-track-body tr'))
        .backgroundImage.includes('data:image/png')""")
    assert first.bounding_box()['height'] == pytest.approx(height, abs=.01)
    expect(first).to_have_css('background-size', '100% 100%')
    expect(rows.last).to_have_css('background-image', 'none')
    assert first.locator('td').count() == 11
    page.get_by_role('button', name='Select tracks', exact=True).click()
    first.locator('.playlist-row-select').check()
    expect(first.locator('.playlist-row-select')).to_be_checked()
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
    expect(page.locator('.global-now-playing [style*="data:image/png"]')).to_have_count(0)


def test_replay_brightens_only_newly_heard_buckets(live_playlist_app, tmp_path, page):
    store, pid, base = (live_playlist_app[key] for key in ('store', 'pid', 'base'))
    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    local = store.conn.execute("SELECT id FROM track_sources WHERE local_id='local-file-0'").fetchone()[0]
    store.playlists.set_playlist_tracks(pid, [local])
    recording = store.tracks.recording_for_source('local-file-0')
    playback_curves.add_levels(_curve_root(store), recording, [(10, .25, .5), (80, .25, .5)])
    page.goto(f'{base}/playlist/{pid}')
    row = page.locator('#playlist-track-body tr')
    expect(row).to_have_css('background-image', re.compile('data:image/png'))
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
            ctx.drawImage(image, 0, 0);
            return indices.map(i => ctx.getImageData(i * 12 + 6, 52, 1, 1).data[3]);
        };
    }""")
    old, gap, end = page.evaluate('opacityAt([10, 50, 80])')
    assert old == end and old > gap == 0
    for play, index, brighter in [('first', 10, [True, False]), ('first', 80, [True, True]),
                                  ('second', 80, [False, True])]:
        before = row.evaluate('row => getComputedStyle(row).backgroundImage')
        page.evaluate("""([play, index]) => window.playbackStatus.sendLocalLevels(
            'local-file-0', play, [[index, .25, .5]])""", [play, index])
        expect(row).not_to_have_css('background-image', before)
        first, gap, last = page.evaluate('opacityAt([10, 50, 80])')
        assert gap == 0
        assert [first > old, last > old] == brighter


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
            playback_curves.add_levels(_curve_root(store), recording, levels)
        radio.state = {**radio.ready, 'history_count': 3, 'history': radio.tracks[:3], 'position': 2}
        radio.playlist = web_templates().get_template('_partials/radio_playlist.html').render(
            session=radio.state, tracks=radio.tracks)
        page.goto(live_app + '/#radio')
        rows = page.locator('.radio-history tr')
        expect(rows).to_have_count(3)
        for history in rows.all():
            expect(history).to_have_css('background-image', re.compile('data:image/png'))
        page.locator('.radio-history').screenshot(
            path=Path(request.config.getoption('output')) / 'on-air-curves.png')
        proposal = page.locator('.radio-proposed-track[data-video-id="radio1"]').first
        expect(proposal).to_have_css('background-image', re.compile('data:image/png'))
        history = rows.first
        history.evaluate("row => row.dataset.recordingId = '4'")
        expect(history).not_to_have_css('background-image', re.compile('data:image/png'))
        history.evaluate("row => row.dataset.recordingId = '2'")
        expect(history).to_have_css('background-image', re.compile('data:image/png'))
        page.reload()
        expect(page.locator('.radio-history tr.has-playback-curve')).to_have_count(3)


def test_song_curve_follows_artist_and_album_navigation(live_artist_app, page):
    base, store = live_artist_app['base'], live_artist_app['store']
    recording = store.tracks.recording_for_source('v1')
    playback_curves.add_levels(_curve_root(store), recording, [(20, .04, .3)])
    page.goto(base + '/artist?name=Artist%20X')
    song = page.locator('.artist-tracks-table tr').filter(has_text='SongA')
    song.scroll_into_view_if_needed()
    expect(song).to_have_css('background-image', re.compile('data:image/png'))
    song.get_by_role('link', name='The Album').click()
    album_song = page.locator('.track-table tr[data-vid="v1"]').first
    album_song.scroll_into_view_if_needed()
    expect(album_song).to_have_css('background-image', re.compile('data:image/png'))
    expect(page.locator('.track-table tr[data-vid="v2"].has-playback-curve')).to_have_count(0)


def test_search_resolves_video_only_results(music_app, store, page):
    base, _ = music_app
    store.tracks.upsert_track('exact-song', 'A favorite song', 'Favorite artist')
    recording = store.tracks.recording_for_source('exact-song')
    playback_curves.add_levels(_curve_root(store), recording, [(10, .09, .5)])
    errors = prepare_page(page, 1440, mock_song=False)
    page.goto(base + '/playlists')
    page.keyboard.press('Control+k')
    page.get_by_role('searchbox', name='Search music').fill('favorite')
    dialog = page.locator('#music-search')
    expect(dialog.locator('[data-library-video="exact-song"]')).to_have_css(
        'background-image', re.compile('data:image/png'))
    dialog.get_by_role('tab', name='YouTube Music', exact=True).click()
    expect(dialog.locator('.music-search-song[data-video-id="exact-song"]')).to_have_css(
        'background-image', re.compile('data:image/png'))
    assert not errors
