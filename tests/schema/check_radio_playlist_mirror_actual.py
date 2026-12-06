"""Check app-owned On Air rotation in a private actual-library snapshot.

The provider and extension are controlled transports: no owner account writes
or audible playback are performed. Real recording selection remains unchanged.
"""
import json
import platform
import time
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from tests.library_image.fixtures import managed_database, report_file
from tests.test_playlist_mirroring import MirrorClient
from tests.test_radio_playlist_mirror_playback import CONTEXT_FIELDS, CONTEXT_NAMES, _dispatch, _settle
from yt_playlist.core.store import Store
from yt_playlist.core import updatecheck
from yt_playlist.web.app import create_app
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN


def _prepared(radio):
    """Wait for queue/stream jobs without waiting for the WebSocket lifetime."""
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        radio.work.command(lambda: None)
        session = radio.session
        if (not session.directions_worker_active and id(session) not in radio._recording_fills
                and (session.exhausted or len(session.tracks) >= max(0, session.position) + 3)):
            return
        time.sleep(.01)
    pytest.fail('The app queue and streams did not finish preparation')


@pytest.mark.parametrize('context_fields', CONTEXT_FIELDS, ids=CONTEXT_NAMES)
def test_actual_on_air_appends_and_plays_one_growing_youtube_queue(monkeypatch, context_fields):
    evidence = {'python': platform.python_version(), 'provider': 'controlled MirrorClient',
                'extension': 'controlled WebSocket; no audible playback',
                'request_context_fields': context_fields}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    # The manager mounts source without wheel metadata; select the normal dev
    # updater behavior without changing any playback or recommendation code.
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.24.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        accounts = store.accounts.get_accounts()
        assert accounts, 'Requires an account identity in the copied library'
        account = next((row for row in accounts if row.is_master), accounts[0])
        remote = MirrorClient()
        app = create_app(store, lambda: {account.id: remote}, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            radio = app.state.ctx.radio
            seed = next(row for row in store.radio_catalog.starter_library_tracks(600) if row['video_id'])
            began = time.perf_counter()
            started = radio.start(recording_key=seed['key'])
            evidence['launch_ms'] = (time.perf_counter() - began) * 1000
            assert started['ok'] and started['app_owned']
            _prepared(radio)
            assert len(store.playlists.device_playlist(started['local_id'])['entries']) == 3
            entry, = started['entries']
            played, mirrored, tokens, windows = [], [], set(), []
            with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as extension:
                for position in range(24):
                    assert client.post('/radio/rotate', json={'episode_id': started['episode_id'],
                        'occurrence_id': entry['occurrenceId']}).json()['ok']
                    _prepared(radio)
                    _settle(client, store, started['local_id'], {account.id: remote})
                    played.append({key: entry.get(key) for key in (
                        'recordingId', 'occurrenceId', 'source', 'videoId', 'title', 'artist')})
                    if entry['source'] == 'youtube':
                        mirrored.append(entry['videoId'])
                        frame, query = _dispatch(client, extension, entry, continuation=position > 0,
                                                 context_fields=context_fields)
                        projection, _ = store.playlists.transfer_projection(started['local_id'])
                        provider_index = next(index for index, row in enumerate(projection)
                                              if row['local_id'] == entry['occurrenceId'])
                        assert query == {'v': [entry['videoId']], 'list': ['PL_MIRROR_1'],
                                         'index': [str(provider_index)]}
                        assert frame['playbackId'] not in tokens
                        assert frame['playlistContext'] == store.playlists.get_playlist(started['local_id']).playlist_scope_id
                        tokens.add(frame['playbackId'])
                        assert [track['videoId'] for track in remote.playlists['PL_MIRROR_1']['tracks']] == [
                            row['video_id'] for row in projection]
                    saved = store.playlists.device_playlist(started['local_id'])
                    assert len(saved['entries']) == position + 3
                    windows.append({'position': position, 'saved': len(saved['entries']),
                                    'forthcoming': [row['recording_id'] for row in saved['entries'][position + 1:]]})
                    if position < 23:
                        following = radio.recording_transition(started['episode_id'], entry['occurrenceId'], advance=True)
                        assert following['ok'], following
                        next_entry, = following['entries']
                        repeated = radio.recording_transition(started['episode_id'], entry['occurrenceId'], advance=True)
                        assert repeated['entries'] == [next_entry]
                        entry = next_entry
                saved = store.playlists.device_playlist(started['local_id'])
                assert [item['recording_id'] for item in saved['entries'][:len(played)]] == [
                    item['recordingId'] for item in played]
                assert remote.creations == 1
                resumed = client.post('/radio/resume', json={'playlist_id': started['local_id'],
                    'episode_id': started['episode_id'], 'position': 0}).json()
                assert resumed['ok']
                _, query = _dispatch(client, extension, resumed['entries'][0],
                                     context_fields=context_fields)
                assert query['list'] == ['PL_MIRROR_1'] and query['index'] == ['0']
                assert store.playlists.device_playlist(started['local_id']) == saved
            evidence.update(played=played, mirrored=mirrored, local_playlist_id=started['local_id'],
                            forward_windows=windows,
                            provider_creations=remote.creations, provider_writes=remote.writes,
                            unique_playback_requests=len(tokens))
            report_file('on-air-growing-playlist.json').write_text(json.dumps(evidence, indent=2))


def test_actual_song_reports_present_and_app_rotation_replenishes_one_saved_playlist(monkeypatch):
    evidence = {'python': platform.python_version(), 'provider': 'controlled MirrorClient',
                'extension': 'controlled song reports and one-way commands; no audible playback'}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.24.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        from yt_playlist.core import playback_feedback
        # Finish the copied inbox through its normal projector before asking
        # for new listening attribution with the recurring worker disabled.
        evidence['existing_feedback'] = store.playback_feedback.pending()
        while store.playback_feedback.pending():
            assert playback_feedback.drain(store) > 0, 'Copied feedback could not make progress'
        accounts = store.accounts.get_accounts()
        account = next((row for row in accounts if row.is_master), accounts[0])
        remote = MirrorClient()
        app = create_app(store, lambda: {account.id: remote}, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            radio = app.state.ctx.radio
            seed = next(row for row in store.radio_catalog.starter_library_tracks(600) if row['video_id'])
            started = radio.start(recording_key=seed['key'])
            assert started['ok']
            _prepared(radio)
            first, = started['entries']
            # Preparation already ran without output. The app queue owns its
            # slot before the extension sends any descriptive song report.
            assert client.post('/radio/rotate', json={
                'episode_id': started['episode_id'], 'occurrence_id': first['occurrenceId'],
            }).json()['ok']
            _prepared(radio)
            _settle(client, store, started['local_id'], {account.id: remote})
            observed = []
            with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as extension:
                frame, _ = _dispatch(client, extension, first)
                token = frame['playbackId']
                for position in range(6):
                    entry, = radio.recordings.entries(radio.session, position=position, count=1)
                    assert entry['source'] == 'youtube', 'This native-autoplay check requires a YouTube successor'
                    projection, _ = store.playlists.transfer_projection(started['local_id'])
                    native_index = next(index for index, row in enumerate(projection)
                                        if row['local_id'] == entry['occurrenceId'])
                    began = time.perf_counter()
                    extension.send_json(dict(type='play', videoId=entry['videoId'], title=entry['title'],
                        artist=entry['artist'], playlist='PL_MIRROR_1', brandKnown=True,
                        brandId=account.brand_account_id or '', playbackId=token, paused=False,
                        videoVerified=True, metadataVerified=True, outputReady=True,
                        listeningId=f'1936-native-{position}',
                        queueItem={'videoId': entry['videoId'], 'playlist': 'PL_MIRROR_1', 'index': native_index}))
                    deadline = time.monotonic() + 8
                    while True:
                        sample = client.get('/bridge/track-end').json()
                        if (sample.get('playing') or {}).get('video_id') == entry['videoId']:
                            break
                        assert time.monotonic() < deadline, sample
                        time.sleep(.01)
                    if position:
                        assert sample['playing']['queue_entry']['occurrenceId'] == entry['occurrenceId']
                    else:
                        assert radio.session.position == 0
                    # Reports identify presentation only. The app's ordinary
                    # occurrence event independently owns progress and refill.
                    assert radio.session.position == max(0, position - 1)
                    assert client.post('/radio/rotate', json={
                        'episode_id': started['episode_id'], 'occurrence_id': entry['occurrenceId'],
                    }).json()['ok']
                    _prepared(radio)
                    _settle(client, store, started['local_id'], {account.id: remote})
                    deadline = time.monotonic() + 8
                    while True:
                        # The copied library retains its real inbox. With the
                        # worker disabled for transport isolation, project its
                        # observations through the same bounded worker entry.
                        playback_feedback.drain(store)
                        listen = store.conn.execute(
                            'SELECT is_generated FROM play_events '
                            'WHERE account_id=? AND video_id=? AND browser_listen_id=?',
                            (account.id, entry['videoId'], f'1936-native-{position}')
                        ).fetchone()
                        if listen is not None:
                            break
                        assert time.monotonic() < deadline, {
                            'missing_listen': position,
                            'pending': store.playback_feedback.pending(),
                            'observed': observed,
                        }
                        time.sleep(.01)
                    assert listen['is_generated'] == 1
                    saved = store.playlists.device_playlist(started['local_id'])
                    assert radio.session.position == position and radio.session.transition == position
                    assert len(saved['entries']) == position + 3
                    assert [track['videoId'] for track in remote.playlists['PL_MIRROR_1']['tracks']] == [
                        row['video_id'] for row in store.playlists.transfer_projection(started['local_id'])[0]]
                    observed.append({'position': position, 'recording_id': entry['recordingId'],
                        'occurrence_id': entry['occurrenceId'], 'video_id': entry['videoId'],
                        'saved': len(saved['entries']), 'event_ms': (time.perf_counter() - began) * 1000})
                assert len(radio.session.heard) == 6
                assert remote.creations == 1
                assert store.conn.execute(
                    "SELECT COUNT(*) FROM play_events WHERE browser_listen_id LIKE '1936-native-%'"
                ).fetchone()[0] == 6
            evidence.update(observed=observed, local_playlist_id=started['local_id'],
                            provider_creations=remote.creations, provider_writes=remote.writes,
                            navigation_requests=1)
            report_file('on-air-app-rotation.json').write_text(json.dumps(evidence, indent=2))


def test_reported_generated_playlists_recover_through_occurrence_playback(monkeypatch):
    evidence = {'python': platform.python_version(), 'provider': 'controlled incomplete MirrorClient',
                'extension': 'controlled WebSocket; no owner audio or provider writes'}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.24.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        remote = MirrorClient()
        observed = []
        for playlist_id in (950, 951, 952):
            playlist = store.playlists.get_playlist(playlist_id)
            if playlist is None:
                archived = store.conn.execute(
                    'SELECT id,title,is_current,device_generated FROM playlists WHERE id=?',
                    (playlist_id,)).fetchone()
                assert archived is not None and not archived['is_current']
                observed.append({'playlist_id': playlist_id, 'archived': dict(archived),
                    'result': 'No longer current in the captured library; not reactivated for QA'})
                continue
            original = store.playlists.device_playlist(playlist_id)
            assert original and original['device_generated']
            state_before = store.playlists.mirror_state(playlist_id)
            projection, _ = store.playlists.transfer_projection(playlist_id)
            assert projection, playlist_id
            provider_id = playlist.provider_playlist_id
            assert provider_id, playlist_id
            remote.playlists[provider_id] = {'title': playlist.title, 'description': '',
                'tracks': [remote._track(projection[0]['video_id'])]}
            app = create_app(store, lambda: {playlist.account_id: remote}, background_work=False)
            with TestClient(app, base_url='http://localhost') as client:
                first_id = original['entries'][0]['id']
                response = client.get(f'/playback/playlist/{playlist_id}/{first_id}')
                assert response.status_code == 200, response.text
                first = response.json()['entry']
                with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as extension:
                    _, query = _dispatch(client, extension, first)
                assert query == {'v': [projection[0]['video_id']], 'list': [provider_id], 'index': ['0']}
                assert [row['videoId'] for row in remote.playlists[provider_id]['tracks']] == [
                    row['video_id'] for row in projection]
                assert store.playlists.device_playlist(playlist_id) == original
                state_after = store.playlists.mirror_state(playlist_id)
                assert state_after['mirror_attempt'] is None
                observed.append({'playlist_id': playlist_id, 'title': playlist.title,
                    'before': state_before, 'after': state_after, 'dispatch': query,
                    'saved_order': original['entries'], 'provider': remote.playlists[provider_id]})
        assert any('dispatch' in row for row in observed), 'Requires a current reported playlist'
        assert remote.creations == 0
        evidence.update(observed=observed, provider_creations=remote.creations,
                        provider_writes=remote.writes)
        report_file('reported-generated-playlist-recovery.json').write_text(json.dumps(evidence, indent=2))


def test_actual_stream_change_keeps_progress_and_uses_the_selected_successor(monkeypatch):
    evidence = {'python': platform.python_version(), 'provider': 'controlled MirrorClient',
                'extension': 'silent one-way command capture; no owner audio or account writes',
                'selection': 'ordinary actual-library candidates and /radio/select'}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    from tests.home_fixture_support import returning_listener

    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.24.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        returning_listener(store, 'radio')
        accounts = store.accounts.get_accounts()
        account = next((row for row in accounts if row.is_master), accounts[0])
        remote = MirrorClient()
        app = create_app(store, lambda: {account.id: remote}, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            ctx = app.state.ctx
            radio = ctx.radio
            seed = next(row for row in store.radio_catalog.starter_library_tracks(600) if row['video_id'])
            started = radio.start(recording_key=seed['key'])
            assert started['ok']
            _prepared(radio)
            first, = started['entries']
            assert client.post('/radio/rotate', json={
                'episode_id': started['episode_id'], 'occurrence_id': first['occurrenceId'],
            }).json()['ok']
            _prepared(radio)
            initial = radio.recordings.entries(radio.session)
            assert len(initial) == 3 and all(entry['source'] == 'youtube' for entry in initial)
            assert store.playlists.reconcile_mirror(started['local_id'], {account.id: remote}) == 'confirmed'
            old_future = {entry['recordingKey'] for entry in initial[1:]}
            state = radio.status()
            branch = next(branch for branch in state['directions'] if not branch['active']
                          and len(branch['tracks']) >= 2
                          and not old_future.intersection(track['key'] for track in branch['tracks'][:2]))
            requests = []
            def dispatch(request, *, intent=None):
                requests.append({'playlist': request.playlist, 'video_ids': request.video_ids,
                                 'refresh': request.refresh, 'advance_from': request.advance_from,
                                 'saved_occurrences': [row['id'] for row in
                                     store.playlists.device_playlist(started['local_id'])['entries']]})
                return True

            monkeypatch.setattr(radio.playback, 'dispatch', dispatch)
            selected = client.post('/radio/select', json={
                'proposal_id': branch['id'], 'menu_id': state['menu_id'],
            }).json()
            assert selected['ok'] and radio.session.position == 0
            _prepared(radio)
            desired = radio.recordings.entries(radio.session)
            assert desired[1]['recordingKey'] == branch['tracks'][0]['key']
            assert requests and all(request['refresh'] for request in requests)
            assert any(request['video_ids'][:2] == tuple(entry['videoId'] for entry in desired[:2])
                       for request in requests)
            requests_before_click = len(requests)
            before_click = store.playlists.device_playlist(started['local_id'])
            heard_before_click = list(radio.session.heard)
            clicked = client.post('/radio/select', json={
                'proposal_id': branch['id'], 'menu_id': selected['menu_id'],
                'recording_key': desired[1]['recordingKey'],
            }).json()
            assert clicked['ok'] and clicked['entries'] == [desired[1]]
            assert store.playlists.device_playlist(started['local_id']) == before_click
            assert radio.session.heard == heard_before_click
            assert len(requests) == requests_before_click, 'Reusing a queued occurrence must not replace its tail'
            radio._sync_recording_queue(radio.session)
            assert requests and requests[-1]['refresh']
            assert requests[-1]['advance_from'][1] == (account.brand_account_id or '')
            assert ctx.bridge.now_playing is None
            assert requests[-1]['video_ids'][1] == desired[1]['videoId']
            # The app adopts the selected occurrence without consulting any
            # extension output. Repeating the slot leaves one transition.
            entry = desired[1]
            for _ in range(2):
                assert client.post('/radio/rotate', json={
                    'episode_id': started['episode_id'], 'occurrence_id': entry['occurrenceId'],
                }).json()['ok']
                _prepared(radio)
            progressed = radio.recordings.entries(radio.session)
            assert [item['occurrenceId'] for item in progressed[:len(desired)]] == [
                item['occurrenceId'] for item in desired]
            assert [track['key'] for track in radio.session.heard] == [
                initial[0]['recordingKey'], desired[1]['recordingKey']]
            assert not old_future.intersection(track['key'] for track in radio.session.heard)
            assert radio.session.transition == 1
            _settle(client, store, started['local_id'], {account.id: remote})
            assert [item['videoId'] for item in remote.playlists['PL_MIRROR_1']['tracks']] == [
                item['videoId'] for item in progressed]
            continued = client.post('/radio/continue', json={
                'episode_id': started['episode_id'], 'occurrence_id': entry['occurrenceId'],
            }).json()
            assert len(progressed) >= 3
            assert continued['ok'] and continued['entries'][0]['occurrenceId'] == progressed[2]['occurrenceId']
            radio._sync_recording_queue(radio.session)
            assert [item['videoId'] for item in remote.playlists['PL_MIRROR_1']['tracks']] == [
                item['video_id'] for item in store.playlists.transfer_projection(started['local_id'])[0]]
            evidence.update(initial=initial, selected_stream=branch,
                selected_queue=desired, queued_song_selection=clicked['entries'],
                progressed_queue=progressed, queue_requests=requests,
                heard=[{'key': track['key'], 'title': track['title'], 'artist': track['artist']}
                       for track in radio.session.heard],
                successor=continued['entries'][0], provider_creations=remote.creations,
                provider_video_ids=[item['videoId'] for item in remote.playlists['PL_MIRROR_1']['tracks']])
            report_file('on-air-stream-switch.json').write_text(json.dumps(evidence, indent=2))
