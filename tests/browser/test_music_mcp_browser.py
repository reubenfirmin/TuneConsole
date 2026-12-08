"""Stdio client commands reach the real local audio player and saved queue."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import sys

import pytest
from playwright.sync_api import expect

from tests.browser.test_mixed_playback_browser import mixed_app  # noqa: F401
from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music  # noqa: F401


pytestmark = pytest.mark.browser


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize('source', ['all', 'youtube'])
@pytest.mark.parametrize('collected_radio', [False, True])
def test_stdio_created_youtube_playlist_plays_through_extension(installed_bridge, source, collected_radio):
    pytest.importorskip('mcp')
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters

    harness = installed_bridge
    base = harness.worker.evaluate('TC_CONFIG.appOrigin')
    selected = []
    for index in range(3):
        harness.store.tracks.upsert_track(
            f'mcp-video-{index}', f'MCP song {index}', 'Artist', '', 30, 1)
        selected.append(harness.store.tracks.track_detail(f'mcp-video-{index}'))
    harness.clients[harness.main]._catalog.update({row['video_id']: {
        'videoId': row['video_id'], 'title': row['title'], 'artists': [{'name': row['artist']}],
        'duration_seconds': 30, 'setVideoId': f'mcp-handle-{index}',
    } for index, row in enumerate(selected)})
    render_music = harness.music_content['render']
    harness.music_content['render'] = lambda: render_music().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")
    remote = _music(harness, '?v=prior&audible=true')
    remote.route('https://music.youtube.com/fixture.wav', lambda route: route.continue_(
        url='https://music.youtube.com/fixture.wav?audible=true'))
    page = harness.context.new_page()
    page.goto(base + '/mcp')
    page.wait_for_function('window.playbackController !== undefined')
    radio = harness.app.state.ctx.radio
    if collected_radio:
        harness.store.tracks.upsert_track('mcp-prior', 'Prior song', 'Prior artist', '', 30, 1)
        harness.clients[harness.main]._catalog['mcp-prior'] = {
            'videoId': 'mcp-prior', 'title': 'Prior song', 'artists': [{'name': 'Prior artist'}],
            'duration_seconds': 30, 'setVideoId': 'prior-handle',
        }
        prior = harness.store.tracks.track_detail('mcp-prior')
        started = radio.start(recording_key=prior['identity_key'])
        assert started['ok'], started
        page.evaluate('entries => window.playbackController.play(entries)', started['entries'])
    else:
        page.evaluate("window.playbackController.play([{source: 'youtube', videoId: 'prior', sourceId: 6333}])")
    page.evaluate("window.playbackController.command('pause')")
    assert page.evaluate('window.playbackController.state().paused')
    if collected_radio:
        assert radio.stop(episode_id=started['episode_id'])['stopped']
        assert radio.work.wait(10)
        assert harness.store.playlists.remove_playlist(started['local_id'])
        radio.session = None
        radio.persistence.last_saved = None
        radio.join()
        assert radio.session.stopped_by_user

    async def create_and_play():
        parameters = StdioServerParameters(command=sys.executable,
            args=['-m', 'yt_playlist.mcp_server', '--url', base])
        async with Client(parameters, raise_exceptions=True) as client:
            saved = (await client.call_tool('create_playlist', {'playlist': {
                'name': 'Chilled Trio', 'tracks': [{'track_id': row['recording_id'],
                    'source': 'youtube', 'source_id': row['id']} for row in selected[:1]]}})).structured_content
            assert saved['status'] == 'confirmed', saved
            appended = (await client.call_tool('append_to_playlist', {'playlist': {
                'playlist_id': saved['playlist_id'], 'tracks': [{'track_id': row['recording_id'],
                    'source': 'youtube', 'source_id': row['id']} for row in selected[1:]]}})).structured_content
            assert appended['status'] == 'confirmed' and appended['added'] == 2, appended
            result = (await client.call_tool('play_music', {'selection': {
                'kind': 'playlist', 'id': saved['playlist_id'], 'source': source}})).structured_content
            assert result['status'] == 'dispatched', result
            assert result['video_id'] == selected[0]['video_id'], result
            return saved

    with ThreadPoolExecutor(max_workers=1) as executor:
        task = executor.submit(lambda: asyncio.run(create_and_play()))
        harness.eventually(task.done, lambda: f'MCP playback did not finish: {page.evaluate("window.playbackController.state()")}',
                           timeout=40)
        saved = task.result()
    harness.eventually(lambda: page.evaluate('''() => {
        const state = window.playbackController.state();
        return state && !state.paused && !state.starting && !state.failed;
    }'''), timeout=35)
    state = page.evaluate('window.playbackController.state()')
    assert state['entry']['playlistId'] == saved['playlist_id']
    assert not state['paused'] and not state['starting'] and not state['failed'], state
    back = page.get_by_role('link', name='Back to playlist: Chilled Trio', exact=True)
    expect(back).to_be_visible()
    expect(back).to_have_attribute('href', f'/playlist/{saved["playlist_id"]}')
    entries = harness.store.playlists.device_playlist(saved['playlist_id'])['entries']
    assert [row['recording_id'] for row in entries] == [row['recording_id'] for row in selected]
    remote.evaluate('id => { fixture.nextVideoIds = [id]; }', selected[1]['video_id'])
    page.evaluate("window.playbackController.command('next')")
    harness.eventually(lambda: page.evaluate('''id => {
        const state = window.playbackController.state();
        return state?.entry.videoId === id && !state.paused && !state.starting;
    }''', selected[1]['video_id']), timeout=35)
    expect(back).to_be_visible()
    back.click()
    expect(page.get_by_role('heading', name='Chilled Trio', exact=True)).to_be_visible()
    assert page.evaluate('window.playbackController.state().entry.videoId') == selected[1]['video_id']


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize('seed', ['track', 'playlist', 'automatic'])
def test_stdio_starts_the_normal_on_air_session(installed_bridge, seed, pytestconfig):
    from pathlib import Path
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters
    from tests.home_fixture_support import returning_listener

    harness = installed_bridge
    returning_listener(harness.store, 'radio')
    render_music = harness.music_content['render']
    harness.music_content['render'] = lambda: render_music().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")
    base = harness.worker.evaluate('TC_CONFIG.appOrigin')
    harness.store.rec_proposals.put_proposals('listening_choices', {
        'home_format': {'episodes': {'radio': 1}}}, 10)
    tracks = []
    for index in range(12):
        harness.store.tracks.upsert_track(f'mcp-radio-{index}', f'Radio song {index}',
                                        f'Artist {index}', '', 30, 1)
        tracks.append(harness.store.tracks.track_detail(f'mcp-radio-{index}'))
    harness.clients[harness.main]._catalog.update({row['video_id']: {
        'videoId': row['video_id'], 'title': row['title'], 'artists': [{'name': row['artist']}],
        'duration_seconds': 30, 'setVideoId': f'radio-handle-{index}',
    } for index, row in enumerate(tracks)})
    remote = _music(harness, '?v=prior&audible=true')
    remote.route('https://music.youtube.com/fixture.wav', lambda route: route.continue_(
        url='https://music.youtube.com/fixture.wav?audible=true'))
    page = harness.context.new_page()
    page.goto(base + '/mcp')
    page.wait_for_function('window.playbackController !== undefined')

    page.set_viewport_size({'width': 1440, 'height': 1100})
    responses = []
    page.on('response', lambda response: responses.append({
        'url': response.url, 'status': response.status, 'body': response.json(),
    }) if response.url == base + '/play' else None)
    console = []
    page.on('console', lambda message: console.append(message.text))

    async def start():
        parameters = StdioServerParameters(command=sys.executable,
            args=['-m', 'yt_playlist.mcp_server', '--url', base])
        async with Client(parameters, raise_exceptions=True) as client:
            selection = {}
            if seed == 'track':
                selection['track_id'] = tracks[0]['recording_id']
            elif seed == 'playlist':
                saved = (await client.call_tool('create_playlist', {'playlist': {
                    'name': 'Radio seed', 'tracks': [{'track_id': row['recording_id']}
                                                    for row in tracks[:3]]}})).structured_content
                selection['playlist_id'] = saved['playlist_id']
            result = (await client.call_tool('start_radio', {'selection': selection})).structured_content
            return result

    with ThreadPoolExecutor(max_workers=1) as executor:
        task = executor.submit(lambda: asyncio.run(start()))
        harness.eventually(task.done, timeout=40)
        result = task.result()
    if result['status'] != 'dispatched':
        diagnostics = {
            'result': result,
            'player': page.evaluate('window.playbackController.state()'),
            'bridge': harness.bridge.now_playing,
            'mirror': harness.store.playlists.mirror_state(result['playlist_id']),
            'responses': responses,
            'console': console,
            'tabs': harness.worker.evaluate('chrome.tabs.query({})'),
            'media': [remote.evaluate('''() => ({url: location.href,
                media: [...document.querySelectorAll('video, audio')].map(media => ({
                    src: media.currentSrc, paused: media.paused, muted: media.muted,
                    volume: media.volume, ready: media.readyState, time: media.currentTime,
                    error: media.error?.message}))})''')],
        }
        report = Path(pytestconfig.getoption('--output'), f'mcp-on-air-{seed}-failure.json')
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(json.dumps(diagnostics, indent=2))
    assert result['status'] == 'dispatched', result
    harness.eventually(lambda: page.evaluate('''() => {
        const state = window.playbackController.state();
        return state && !state.paused && !state.failed && !state.starting;
    }'''), timeout=35)
    playing = page.evaluate('window.playbackController.state()')
    assert playing['entry']['radio']['episode_id'] == result['episode_id']
    assert playing['entry']['playlistId'] == result['playlist_id']
    assert not playing['paused'] and not playing['failed'] and not playing['starting']
    if seed != 'automatic':
        assert playing['entry']['recordingId'] == tracks[0]['recording_id']
    import re
    back = page.get_by_role('link', name=re.compile(r'^Back to radio:'))
    expect(back).to_be_visible()
    back.click()
    expect(page.locator('.radio-session')).to_be_visible(timeout=15000)
    expect(page.locator('.radio-playlist tr[aria-current=true]')).to_have_count(1, timeout=15000)
    expect(page.locator('.radio-direction')).to_have_count(4)
    page.wait_for_function('''() => document.getAnimations().every(animation =>
        animation.effect.getComputedTiming().iterations === Infinity ||
        animation.playState === 'finished')''')
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / f'mcp-on-air-{seed}.png', full_page=True)
    harness.eventually(lambda: len(harness.store.playlists.device_playlist(result['playlist_id'])['entries']) >= 2,
                       timeout=15)
    next_video = harness.store.playlists.device_playlist(result['playlist_id'])['entries'][1]['primary_video_id']
    remote.evaluate('id => { fixture.nextVideoIds = [id]; }', next_video)
    page.evaluate("window.playbackController.command('next')")
    harness.eventually(lambda: page.evaluate('''previous => {
        const state = window.playbackController.state();
        return state?.entry.occurrenceId !== previous && !state.paused && !state.starting && !state.failed;
    }''', playing['entry']['occurrenceId']), timeout=35)
    assert harness.app.state.ctx.radio.status()['episode_id'] == result['episode_id']


def test_stdio_search_metadata_save_and_play_in_the_app(mixed_app, page, store):
    pytest.importorskip('mcp')
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters

    base, _, music = mixed_app
    page.goto(base + '/setup?tab=local-music')
    page.get_by_label('Music folder', exact=True).fill(str(music))
    page.get_by_role('button', name='Scan folder').click()
    expect(page.get_by_role('tabpanel', name='Local music').get_by_role('status')).to_have_text('Folder scanned.')
    page.wait_for_function("window.playbackController !== undefined")

    async def workflow():
        parameters = StdioServerParameters(command=sys.executable,
            args=['-m', 'yt_playlist.mcp_server', '--url', base])
        async with Client(parameters, raise_exceptions=True) as client:
            capabilities = (await client.call_tool('music_capabilities', {})).structured_content
            assert 'vibe.relax' in capabilities['metrics']
            songs = (await client.call_tool('search_music', {'filters': {'source': 'local', 'sort': 'title'}})).structured_content
            assert len(songs['results']) == 2
            local_albums = (await client.call_tool('search_music', {'filters': {
                'kind': 'albums', 'source': 'local', 'query': 'Local release'}})).structured_content
            assert any(album['title'] == 'Local release' and album['href']
                       for album in local_albums['results'])
            registered_album = next(album for album in local_albums['results'] if album['title'] == 'Local release')
            local_result = (await client.call_tool('play_music', {'selection': {
                'kind': 'album', 'id': registered_album['id']}})).structured_content
            assert local_result['status'] == 'playing' and local_result['source'] == 'local', local_result
            ordered = list(reversed(songs['results']))
            metadata = (await client.call_tool('get_track_metadata', {'track_id': ordered[0]['track_id']})).structured_content
            assert metadata['audio_attributes']['bpm']['value'] is None
            direct = (await client.call_tool('play_music', {'selection': {'kind': 'track',
                'id': ordered[1]['track_id'], 'source_id': ordered[1]['selected_source']['source_id']}})).structured_content
            assert direct['status'] == 'playing' and direct['source'] == 'local', direct
            store.collection.cache_album_tracklist('mcp-local-release', 'MCP local album', 'Artist', None, [], entries=[
                {'entry_id': row['selected_source']['source_id'], 'position': i} for i, row in enumerate(ordered)])
            album = store.collection.album_id('mcp-local-release')
            album_result = (await client.call_tool('play_music', {'selection': {
                'kind': 'album', 'id': album, 'source': 'local'}})).structured_content
            assert album_result['status'] == 'playing' and album_result['source'] == 'local', album_result
            missing = (await client.call_tool('play_music', {'selection': {'kind': 'track',
                'id': ordered[0]['track_id'], 'source_id': 999999}})).structured_content
            assert missing['status'] == 'unavailable'
            saved = (await client.call_tool('create_playlist', {'playlist': {'name': 'From MCP', 'tracks': [
                {'track_id': row['track_id'], 'source_id': row['selected_source']['source_id']} for row in ordered]}})).structured_content
            result = (await client.call_tool('play_music', {'selection': {'kind': 'playlist', 'id': saved['playlist_id']}})).structured_content
            assert result['status'] == 'playing', result
            return saved, ordered

    with ThreadPoolExecutor(max_workers=1) as executor:
        task = executor.submit(lambda: asyncio.run(workflow()))
        try:
            page.wait_for_function("window.playbackController.state()?.entry?.playlistId !== undefined", timeout=30_000)
        finally:
            if task.done():
                task.result(timeout=10)
        saved, ordered = task.result(timeout=10)
    state = page.evaluate('window.playbackController.state()')
    assert state['entry']['mediaUrl'] == '/local-audio/' + ordered[0]['selected_source']['local_id']
    assert not state['paused'] and not state['failed']
    playlist = store.playlists.repository.device_playlist(saved['playlist_id'])
    assert [r['recording_id'] for r in playlist['entries']] == [r['track_id'] for r in ordered]
    assert [r['track_source_id'] for r in playlist['entries']] == [r['selected_source']['source_id'] for r in ordered]
    page.evaluate("window.playbackController.command('next')")
    page.wait_for_function('(url) => window.playbackController.state()?.entry.mediaUrl === url',
        arg='/local-audio/' + ordered[1]['selected_source']['local_id'])


def test_stdio_local_album_keeps_the_order_shown_in_the_app(mixed_app, page, monkeypatch):
    pytest.importorskip('mcp')
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters
    from yt_playlist.library import local_music

    read_tags = local_music.read_audio_tags

    def album_tags(*args):
        return {**read_tags(*args), 'artist': 'Artist', 'album': 'Local release'}

    monkeypatch.setattr(local_music, 'read_audio_tags', album_tags)
    base, _, music = mixed_app
    page.goto(base + '/setup?tab=local-music')
    page.get_by_label('Music folder', exact=True).fill(str(music))
    page.get_by_role('button', name='Scan folder').click()
    expect(page.get_by_role('tabpanel', name='Local music').get_by_role('status')).to_have_text('Folder scanned.')
    parameters = StdioServerParameters(command=sys.executable, args=['-m', 'yt_playlist.mcp_server', '--url', base])

    async def search():
        async with Client(parameters, raise_exceptions=True) as client:
            return (await client.call_tool('search_music', {'filters': {
                'kind': 'albums', 'source': 'local', 'query': 'Local release'}})).structured_content['results'][0]

    with ThreadPoolExecutor(max_workers=1) as executor:
        album = executor.submit(lambda: asyncio.run(search())).result(timeout=15)
        page.goto(base + album['href'])
        expect(page.get_by_role('heading', name='Local release', exact=True)).to_be_visible()
        rows = page.locator('main.page-album tbody tr').all_text_contents()
        assert len(rows) == 2 and 'First local' in rows[0] and 'Second local' in rows[1]

        async def play():
            async with Client(parameters, raise_exceptions=True) as client:
                return (await client.call_tool('play_music', {'selection': {
                    'kind': 'album', 'id': album['id'], 'source': 'local'}})).structured_content

        task = executor.submit(lambda: asyncio.run(play()))
        page.wait_for_function("() => window.playbackController.state()?.entry.title === 'First local'")
        result = task.result(timeout=10)
        assert result['status'] == 'playing' and result['source'] == 'local', result
        page.evaluate("window.playbackController.command('next')")
        page.wait_for_function("() => window.playbackController.state()?.entry.title === 'Second local'")
