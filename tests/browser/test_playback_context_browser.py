"""Actual Music audio owns Now Playing without rewriting a saved app context."""

import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser.test_generated_launch_browser import (
    _await_playback,
    _published_queue,
    generated_board_app,
    generated_board_template,
    generation_app,
)


def _launch_mix(page, store, provider):
    card = page.locator('#gen-wheelhouse')
    selected = card.locator('[data-tracks]').evaluate(
        'card => JSON.parse(card.dataset.tracks).map(track => track.video_id)')
    card.locator('.gen-poster-cell').first.click()
    expect(card.locator('.gen-focus')).to_be_visible()
    with page.expect_response(lambda response: response.url.endswith('/home/generate')) as saved:
        card.get_by_role('button', name='Save and play this mix', exact=True).click()
    assert saved.value.status == 200
    page.wait_for_url('**' + saved.value.json()['playlist_url'])
    playlist = int(saved.value.json()['playlist_url'].rsplit('/', 1)[1])
    remote = _published_queue(page, store, playlist, provider)
    _await_playback(page, remote)
    page.evaluate('window.playbackStatus.refresh()')
    page.wait_for_function('''video => {
      const state = window.playbackController.state();
      return state?.entry.videoId === video && !state.starting && !state.paused && state.entry.nativeOccurrence === true;
    }''', arg=selected[0])
    return playlist, remote, selected


def _queue(page):
    return page.evaluate('''() => ({state: window.playbackController.state(),
      saved: JSON.parse(localStorage.getItem('tuneconsole.playback.queue')),
      status: window.playbackController.nativeStatus()})''')


def _observe(page, bridge, snapshot):
    # Enter through the same captured-player and HTTP-status path as the
    # companion. Do not inject a queue_entry or call the JS controller directly.
    bridge.observe_player(snapshot)
    page.evaluate('window.playbackStatus.refresh()')
    page.wait_for_function('''video =>
      window.playbackController.nativeStatus()?.now_playing?.video_id === video''',
                           arg=snapshot['video_id'])


def _evidence(page, output_path, name, **details):
    destination = Path(output_path)
    destination.mkdir(parents=True, exist_ok=True)
    (destination / (name + '.json')).write_text(json.dumps(
        {**details, **_queue(page)}, indent=2, default=str))
    page.screenshot(path=destination / (name + '.png'), full_page=True)


def _record_commands(monkeypatch, bridge):
    commands = []
    send_control, request_control = bridge.send_control, bridge.request_control

    def observed_control(payload, **kwargs):
        commands.append(dict(payload))
        return send_control(payload, **kwargs)

    async def observed_request(payload, **kwargs):
        commands.append(dict(payload))
        return await request_control(payload, **kwargs)

    monkeypatch.setattr(bridge, 'send_control', observed_control)
    monkeypatch.setattr(bridge, 'request_control', observed_request)
    return commands


@pytest.mark.browser
def test_unrelated_same_document_audio_pauses_saved_context_without_touching_output(
        generation_app, page, store, monkeypatch, output_path):
    _, provider, bridge, frames = generation_app
    playlist, remote, selected = _launch_mix(page, store, provider)
    before = _queue(page)
    commands = _record_commands(monkeypatch, bridge)
    store.tracks.upsert_track('unrelated-context-song', 'A different song', 'Another artist')
    actual_recording = store.tracks.recording_for_source('unrelated-context-song')
    original = dict(bridge.now_playing)
    unrelated = {**original, 'video_id': 'unrelated-context-song',
        'title': 'A different song', 'artist': 'Another artist', 'metadata_verified': True,
        # A stale retained playlist and the same immutable document token are
        # deliberately insufficient: neither identifies the actual song.
        'playlist_ytm_id': remote, 'playlist_context': remote, 'position': 17,
        'paused': False, 'ended': False, 'output_ready': True}
    unrelated.pop('queue_item', None)
    _observe(page, bridge, unrelated)
    expect(page.locator('.global-now-playing .hs-now-title')).to_have_text('A different song')
    expect(page.locator('.global-now-playing .hs-now-title')).to_have_attribute(
        'href', f'/track/recording/{actual_recording}')
    page.wait_for_function('() => window.playbackController.state()?.paused === true')
    after = _queue(page)
    _evidence(page, output_path, 'unrelated-playing-context-paused', before=before,
              commands=commands, provider_tracks=provider._tracks[remote])
    assert after['status']['now_playing']['playback_id'] == original['playback_id']
    assert after['status']['now_playing']['recording_id'] == actual_recording
    assert after['status']['now_playing']['paused'] is False
    assert after['status']['now_playing'].get('queue_entry') is None
    assert after['state']['entry'] == before['state']['entry']
    assert after['state']['index'] == before['state']['index']
    assert after['saved']['entries'] == before['saved']['entries']
    assert after['saved']['index'] == before['saved']['index']
    assert [row['video_id'] for row in store.charts.playlist_tracks_detail(playlist)] == selected
    assert [row['videoId'] for row in provider._tracks[remote]] == selected
    assert not commands and len(frames) == len(provider.created) == 1

    # The unrelated song's end carries the same document token too. It must
    # leave this saved occurrence paused instead of continuing the old mix.
    bridge.track_ended(unrelated['video_id'], original['playback_id'])
    _observe(page, bridge, {**unrelated, 'ended': True, 'paused': True})
    ended = _queue(page)
    _evidence(page, output_path, 'unrelated-ended-context-retained', before=before,
              commands=commands)
    assert ended['state']['paused'] is True
    assert ended['state']['entry'] == before['state']['entry']
    assert ended['state']['index'] == before['state']['index']
    assert ended['saved']['entries'] == before['saved']['entries']
    assert not commands and len(frames) == 1

    # Explicit Play selects the retained playlist, rather than sending a
    # transport resume to the unrelated song in that same Music document.
    page.locator('.playlist-play').click()
    page.wait_for_function('''video => {
      const state = window.playbackController.state();
      return state?.entry.videoId === video && !state.paused && !state.starting;
    }''', arg=selected[0])
    resumed = _queue(page)
    _evidence(page, output_path, 'explicit-play-resumes-retained-playlist', before=before,
              commands=commands, frames=frames)
    for identity in ('playlistId', 'occurrenceId', 'recordingId', 'videoId'):
        assert resumed['state']['entry'][identity] == before['state']['entry'][identity]
    assert resumed['state']['index'] == before['state']['index']
    assert [entry['occurrenceId'] for entry in resumed['saved']['entries']] == [
        entry['occurrenceId'] for entry in before['saved']['entries']]
    assert bridge.now_playing['video_id'] == selected[0] and not bridge.now_playing['paused']
    assert [row['video_id'] for row in store.charts.playlist_tracks_detail(playlist)] == selected
    assert [row['videoId'] for row in provider._tracks[remote]] == selected
    assert len(frames) == 2 and len(provider.created) == 1


@pytest.mark.browser
@pytest.mark.parametrize('position', [0, 1], ids=['current-song', 'next-song'])
def test_different_recording_of_queue_song_keeps_occurrence_and_actual_identity(
        generation_app, page, store, output_path, position):
    _, provider, bridge, frames = generation_app
    playlist, remote, selected = _launch_mix(page, store, provider)
    before = _queue(page)
    expected = before['saved']['entries'][position]
    actual_video = 'different-recording-of-saved-song'
    actual_title = expected['title'] + ' (Live)'
    store.tracks.upsert_track(actual_video, actual_title, expected['artist'], duration_s=271)
    actual_recording = store.tracks.recording_for_source(actual_video)
    assert actual_recording != expected['recordingId']
    playing = {**bridge.now_playing, 'video_id': actual_video, 'title': actual_title,
        'artist': expected['artist'], 'metadata_verified': True,
        'playlist_ytm_id': remote if position == 0 else 'A_DIFFERENT_EXPECTED_STREAM',
        'playlist_context': remote,
        'position': 23, 'paused': False, 'ended': False, 'output_ready': True}
    playing.pop('queue_item', None)
    _observe(page, bridge, playing)
    expect(page.locator('.global-now-playing .hs-now-title')).to_have_text(actual_title)
    expect(page.locator('.global-now-playing .hs-now-title')).to_have_attribute(
        'href', f'/track/recording/{actual_recording}')
    page.wait_for_function('''expected => {
      const state = window.playbackController.state();
      return state?.index === expected.index && state.entry.videoId === expected.video && !state.paused;
    }''', arg={'index': position, 'video': actual_video})
    after = _queue(page)
    _evidence(page, output_path, f'loose-match-{position}', before=before,
              actual_recording=actual_recording, provider_tracks=provider._tracks[remote])
    observed = after['status']['now_playing']
    assert observed['recording_id'] == actual_recording
    assert observed['queue_entry']['playlistId'] == playlist
    assert observed['queue_entry']['occurrenceId'] == expected['occurrenceId']
    assert observed['queue_entry']['actualRecordingId'] == actual_recording
    assert after['state']['entry']['playlistId'] == playlist
    assert after['state']['entry']['occurrenceId'] == expected['occurrenceId']
    assert after['state']['entry']['recordingId'] == expected['recordingId']
    assert after['state']['entry']['actualRecordingId'] == actual_recording
    assert [entry['occurrenceId'] for entry in after['saved']['entries']] == [
        entry['occurrenceId'] for entry in before['saved']['entries']]
    assert [row['video_id'] for row in store.charts.playlist_tracks_detail(playlist)] == selected
    assert [row['videoId'] for row in provider._tracks[remote]] == selected
    expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute(
        'data-vid', selected[position])
    assert len(frames) == len(provider.created) == 1


@pytest.mark.browser
def test_album_context_retains_unrelated_output_then_adopts_its_existing_song(
        generation_app, page, store, monkeypatch, output_path):
    from tests.conftest import _track
    from yt_playlist.library.album_catalog import remember_album
    from yt_playlist.library.album_fetch import fetch_album

    base, provider, bridge, frames = generation_app
    browse = 'MPRE_context_album'
    provider._albums[browse] = {
        'audioPlaylistId': 'ALBUM_CONTEXT_NATIVE', 'title': 'Context Album', 'type': 'Album',
        'artists': [{'name': 'Context Artist'}], 'year': '2004', 'thumbnails': [],
        'tracks': [
            {'videoId': 'album-context-one', 'title': 'Album Opening', 'duration': '3:20',
             'artists': [{'name': 'Context Artist'}]},
            {'videoId': 'album-context-two', 'title': 'Album Finale', 'duration': '3:30',
             'artists': [{'name': 'Context Artist'}]},
        ],
    }
    provider._catalog.update({
        row['videoId']: _track(row['videoId'], row['title'], 'Context Artist', album='Context Album')
        for row in provider._albums[browse]['tracks']
    })
    # Start from an ordinary published album, so its visible Play action uses
    # the shared saved album queue rather than the uncached provider shortcut.
    remember_album(store, browse, fetch_album(provider, browse))
    browser_logs = []
    page.on('console', lambda message: browser_logs.append(message.text))
    page.on('pageerror', lambda error: browser_logs.append(str(error)))
    page.goto(base + '/album?browse=' + browse)
    with page.expect_response('**/api/music/play') as response:
        page.get_by_role('button', name='Play Context Album', exact=True).click()
    if response.value.json()['status'] not in ('playing', 'dispatched'):
        _evidence(page, output_path, 'album-start-failed', response=response.value.json(),
                  browser_logs=browser_logs, frames=frames, playing=bridge.now_playing)
    # Keep the normal entry-point response assertion below the observation
    # proof, so a caller regression still leaves evidence of context behavior.
    launch_result = response.value.json()
    page.wait_for_function('''() => {
      const state = window.playbackController.state();
      return state?.entry.videoId === 'album-context-one' && !state.starting && !state.paused;
    }''')
    before = _queue(page)
    album_context = frames[0]['albumContext']
    assert type(album_context) is int and album_context > 0
    assert album_context == before['state']['entry']['albumId']
    commands = _record_commands(monkeypatch, bridge)
    # The command's document-bound candidate survives native song changes.
    # Neither observation below has a native album browse hint; membership
    # must be checked against the album selected by that real Play command.
    original = {**bridge.now_playing, 'album_context': album_context}
    original.pop('album_browse_id', None)
    store.tracks.upsert_track('outside-album', 'An unrelated album song', 'Outside Artist')
    unrelated = {**original, 'video_id': 'outside-album', 'title': 'An unrelated album song',
        'artist': 'Outside Artist', 'metadata_verified': True,
        'playlist_ytm_id': 'ALBUM_CONTEXT_NATIVE', 'position': 11,
        'paused': False, 'ended': False, 'output_ready': True}
    _observe(page, bridge, unrelated)
    expect(page.locator('.global-now-playing .hs-now-title')).to_have_text('An unrelated album song')
    page.wait_for_function('() => window.playbackController.state()?.paused === true')
    after = _queue(page)
    _evidence(page, output_path, 'album-unrelated-context-paused', before=before,
              commands=commands, frames=frames)
    assert after['state']['entry'] == before['state']['entry']
    assert after['state']['index'] == before['state']['index']
    assert after['saved']['entries'] == before['saved']['entries']
    assert after['status']['now_playing']['paused'] is False
    assert after['status']['now_playing'].get('queue_entry') is None
    assert after['status']['now_playing'].get('album_entry') is None
    assert after['status']['now_playing']['album_context'] == album_context
    assert not after['status']['now_playing'].get('album_browse_id')
    assert not commands and len(frames) == 1

    bridge.track_ended(unrelated['video_id'], original['playback_id'])
    _observe(page, bridge, {**unrelated, 'ended': True, 'paused': True})
    ended = _queue(page)
    assert ended['state']['entry'] == before['state']['entry']
    assert ended['state']['index'] == before['state']['index']
    assert ended['saved']['entries'] == before['saved']['entries']
    assert ended['state']['paused'] is True
    assert not commands and len(frames) == 1

    expected = before['saved']['entries'][1]
    video, title = 'album-finale-live', expected['title'] + ' (Live)'
    store.tracks.upsert_track(video, title, expected['artist'], duration_s=277)
    actual_recording = store.tracks.recording_for_source(video)
    assert actual_recording != expected['recordingId']
    _observe(page, bridge, {**original, 'video_id': video, 'title': title,
        'artist': expected['artist'], 'metadata_verified': True,
        'playlist_ytm_id': 'A_DIFFERENT_EXPECTED_STREAM', 'position': 29,
        'paused': False, 'ended': False, 'output_ready': True})
    expect(page.locator('.global-now-playing .hs-now-title')).to_have_text(title)
    expect(page.locator('.global-now-playing .hs-now-title')).to_have_attribute(
        'href', f'/track/recording/{actual_recording}')
    page.wait_for_function('''video => {
      const state = window.playbackController.state();
      return state?.index === 1 && state.entry.videoId === video && !state.paused;
    }''', arg=video)
    matched = _queue(page)
    _evidence(page, output_path, 'album-loose-existing-song', before=before,
              actual_recording=actual_recording, commands=commands, frames=frames)
    assert matched['state']['entry']['albumId'] == expected['albumId']
    assert matched['state']['entry']['recordingId'] == expected['recordingId']
    assert matched['state']['entry']['actualRecordingId'] == actual_recording
    assert matched['status']['now_playing']['recording_id'] == actual_recording
    assert matched['status']['now_playing']['album_entry']['albumId'] == expected['albumId']
    assert matched['status']['now_playing']['album_entry']['recordingId'] == expected['recordingId']
    assert matched['status']['now_playing']['album_context'] == album_context
    assert not matched['status']['now_playing'].get('album_browse_id')
    assert [entry['recordingId'] for entry in matched['saved']['entries']] == [
        entry['recordingId'] for entry in before['saved']['entries']]
    assert not commands and len(frames) == 1
    assert launch_result['status'] in ('playing', 'dispatched'), launch_result
