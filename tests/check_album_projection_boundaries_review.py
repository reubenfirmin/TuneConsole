"""Independent disposition of Album assertions after durable observation capture."""
import json
import re
import socket
from pathlib import Path
from threading import Event

import pytest
import uvicorn

from tests import test_album_web as journey
from tests.conftest import FakeClient
from tests.live_server import LiveServer
from tests.test_album_web import (
    _pristine_current_schema, album_routes, home_page_bytecode,
    store, without_metadata_providers,
)
from tests.test_music_search import wait_for_projection
from yt_playlist.core import playback_feedback
from yt_playlist.library import live_plays, player_events
from yt_playlist.rec import choice_evidence
from yt_playlist.web.app import create_app
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN


@pytest.mark.parametrize('saved', [False, True])
def test_first_album_response_and_projected_response_keep_complete_rows(store, saved, record_property):
    if saved:
        store.collection.add_saved_album({'browse': 'MPREb_x', 'title': 'The Album', 'artist': 'Artist X'})
    client, remote, _ = journey._client(store)
    remote._albums['MPREb_x']['audioPlaylistId'] = 'OLAK5uy_album'
    first = client.get('/album?browse=MPREb_x')
    pending = store.playback_feedback.pending()
    wait_for_projection(lambda: store.playback_feedback.pending(), 0)
    second = client.get('/album?browse=MPREb_x')
    wait_for_projection(lambda: store.playback_feedback.pending(), 0)
    observed = {'saved': saved, 'initial_status': first.status_code,
        'initial_pending': pending,
        'initial_rows': first.context['table_tracks'],
        'projected_rows': second.context['table_tracks'],
        'initial_track_links': re.findall(r'href="(/track/recording/\d+)"', first.text),
        'projected_track_links': re.findall(r'href="(/track/recording/\d+)"', second.text),
        'initial_durations': [value in first.text for value in ('3:01', '2:40')],
        'projected_durations': [value in second.text for value in ('3:01', '2:40')]}
    record_property('observed', json.dumps(observed))
    assert first.status_code == second.status_code == 200
    assert [row['video_id'] for row in second.context['table_tracks']] == ['v1', 'v2']
    assert [row['duration'] for row in second.context['table_tracks']] == [181, 160]
    assert len(observed['projected_track_links']) == 2
    assert observed['projected_durations'] == [True, True]


@pytest.mark.parametrize('original', [
    journey.test_create_playlist_from_album_keeps_confirmed_versions_in_album_order,
    journey.test_album_play_requires_connection_and_confirms_exact_queue_separately,
    journey.test_successive_deliberate_album_selections_from_one_menu_are_retained,
], ids=['confirmed-album-order', 'choice-and-exact-start', 'three-deliberate-choices'])
def test_original_saved_outcomes_after_normal_projection(store, monkeypatch, original):
    from fastapi.testclient import TestClient
    get, post = TestClient.get, TestClient.post
    record_playback = choice_evidence.record_playback

    def wait_result(fn, *args, **kwargs):
        result = fn(*args, **kwargs)
        wait_for_projection(lambda: store.playback_feedback.pending(), 0)
        return result

    monkeypatch.setattr(TestClient, 'get', lambda *a, **k: wait_result(get, *a, **k))
    monkeypatch.setattr(TestClient, 'post', lambda *a, **k: wait_result(post, *a, **k))
    monkeypatch.setattr(choice_evidence, 'record_playback',
                        lambda *a, **k: wait_result(record_playback, *a, **k))
    original(store)


@pytest.mark.parametrize('first_report,second_report,second_start', [
    ('exact', 'exact', None), ('exact', 'exact', 11), ('exact', 'exact', 300),
    ('standalone', 'exact', 300), ('browse', 'exact', 11), ('browse', 'exact', 300),
    ('exact', 'browse', 300), ('browse', 'browse', None),
])
def test_repeated_album_frames_preserve_original_exact_attribution(
        store, first_report, second_report, second_start, record_property):
    client, remote, account = journey._client(store)
    first_album, first_queue = 'MPREb_x', 'OLAK5uy_album'
    other_album, other_queue = 'MPREb_other', 'OLAK5uy_other'
    remote._albums[first_album]['audioPlaylistId'] = first_queue
    remote._albums[other_album] = {**remote._albums[first_album], 'audioPlaylistId': other_queue}
    opportunity = choice_evidence.issue(store, 'albums', [
        {'id': first_album, 'keys': ['one|artist x'], 'score': 1},
        {'id': other_album, 'keys': ['one|artist x'], 'score': .9}], 0, context={})
    sent, now = [], [1]
    ctx = client.app.state.ctx
    ctx.now_fn = lambda: now[0]
    ctx.bridge = journey._album_bridge(sent)

    def select(album, queue, action):
        assert client.post('/album/play', data={'browse_id': album, 'opportunity_id': opportunity,
                                               'action_id': action}).status_code == 204
        assert sent[-1]['url'] == f'https://music.youtube.com/watch?v=v1&list={queue}'
        wait_for_projection(lambda: store.playback_feedback.pending(), 0)
        assert store.rec_ledger.album_playback_context()['at'] == now[0]

    def report(album, queue, at):
        return live_plays.handle_play_event(ctx, {'type': 'play', 'videoId': 'v1',
            'title': 'One', 'artist': 'Artist X', 'albumBrowseId': album, 'playlist': queue,
            'brandKnown': True, 'brandId': '', 'videoVerified': True, 'metadataVerified': True,
            'position': 0, 'duration': 180}, at)

    if first_report != 'standalone':
        select(first_album, first_queue, 'first-choice')
    assert report(first_album if first_report != 'standalone' else '',
                  first_queue if first_report == 'exact' else '', 10)
    album, queue, action = first_album, first_queue, 'first-choice'
    expected = [(first_album, 10)] if first_report != 'standalone' else []
    if second_start is not None:
        now[0] = second_start - .25
        album, queue, action = other_album, other_queue, 'second-choice'
        select(album, queue, action)
        assert report(album, queue if second_report == 'exact' else '', second_start)
        expected.append((album, second_start))
    at = second_start or 10
    # These booleans now acknowledge capture. Saved deduplication below must
    # still satisfy the original exact occurrence/album/action expectations.
    assert report(album, queue, at + .25)
    assert report(album, queue, at + 5)
    assert player_events.handle_player_event(ctx, {'kind': 'rate', 'brandKnown': True,
        'brandId': '', 'requestedAt': (at + 10) * 1000,
        'href': (f'https://music.youtube.com/watch?v=v1&list={queue}' if second_report == 'exact'
                 else f'https://music.youtube.com/browse/{album}'),
        'url': 'https://music.youtube.com/youtubei/v1/like/like', 'phase': 'settled',
        'success': True, 'httpStatus': 200, 'body': json.dumps({'target': {'videoId': 'v1'}})}, at + 11)
    wait_for_projection(lambda: store.playback_feedback.pending(), 0)
    responses = store.rec_ledger.evidence().records('response')
    starts = [(row['option_id'], row['at']) for row in responses if row['kind'] == 'start']
    saves = [(row['details']['choice_action_id'], row['option_id'])
             for row in responses if row['kind'] == 'save']
    record_property('observed', json.dumps({'expected_starts': expected, 'saved_starts': starts,
        'expected_save': [action, album], 'saved_saves': saves,
        'rating': store.tracks.item_rating(account, 'v1')}))
    assert store.tracks.item_rating(account, 'v1')['status'] == 'LIKE'
    assert starts == expected
    assert saves == [(action, album)]


@pytest.mark.browser
def test_first_saved_album_render_and_after_projection_in_browser(store, page, request, record_property):
    account = store.accounts.upsert_account('main', None, True)
    store.collection.add_saved_album({'browse': 'MPREb_x', 'title': 'The Album', 'artist': 'Artist X'})
    albums = journey._album()
    remote = FakeClient(albums=albums, catalog={track['videoId']: track
                        for album in albums.values() for track in album['tracks']})
    app = create_app(store, lambda: {account: remote}, now_fn=lambda: 1.0)
    evidence = Path(request.config.getoption('output'))
    evidence.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({'width': 1600, 'height': 1100})
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
        with LiveServer(server, sockets=[sock]):
            page.goto(f'http://127.0.0.1:{port}/album?browse=MPREb_x')
            page.screenshot(path=evidence / 'saved-album-first-response.png', full_page=True)
            first = page.locator('.album-track-table tbody').inner_text()
            wait_for_projection(lambda: store.playback_feedback.pending(), 0)
            page.screenshot(path=evidence / 'saved-album-after-projection.png', full_page=True)
            settled = page.locator('.album-track-table tbody').inner_text()
            page.reload()
            page.screenshot(path=evidence / 'saved-album-after-reload.png', full_page=True)
            reloaded = page.locator('.album-track-table tbody').inner_text()
            record_property('rendered', json.dumps({'first_rows': first,
                'after_projection_rows': settled, 'after_reload_rows': reloaded}))
            assert 'One' in reloaded and 'Two' in reloaded


def test_socket_album_switch_keeps_both_already_admitted_starts(store, monkeypatch, record_property):
    client, remote, account = journey._client(store)
    first, second = 'MPREb_x', 'MPREb_other'
    remote._albums[first]['audioPlaylistId'] = 'OLAK-first'
    remote._albums[second] = {**remote._albums[first], 'audioPlaylistId': 'OLAK-second'}
    opportunity = choice_evidence.issue(store, 'albums', [
        {'id': first, 'keys': ['one|artist x'], 'score': 1},
        {'id': second, 'keys': ['one|artist x'], 'score': .9}], 0, context={})
    ctx, clock = client.app.state.ctx, [1.]
    ctx.now_fn = lambda: clock[0]
    entered, release = Event(), Event()
    prepare = playback_feedback._prepare

    def held_prepare(subject, row):
        if row['kind'] == 'live' and not release.is_set():
            entered.set()
            assert release.wait(15)
        return prepare(subject, row)

    def select(album, action, at):
        clock[0] = at
        response = client.post('/album/play', data={'browse_id': album,
            'opportunity_id': opportunity, 'action_id': action})
        assert response.status_code == 204 and 'HX-Trigger' in response.headers

    def send(socket, album, queue, at, sequence):
        clock[0] = at
        socket.send_json({'type': 'play', 'videoId': 'v1', 'title': 'One', 'artist': 'Artist X',
            'albumBrowseId': album, 'playlist': queue, 'brandKnown': True, 'brandId': '',
            'videoVerified': True, 'metadataVerified': True, 'outputReady': True, 'paused': False,
            'listeningId': 'first' if sequence == 1 else 'second'})
        socket.send_json({'type': 'sensor-health', 'healthy': True,
                          'ytmTabs': sequence, 'respondingTabs': 1})
        wait_for_projection(lambda: (ctx.bridge.sensor_health or {}).get('ytm_tabs'), sequence)

    with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as socket:
        select(first, 'first-choice', 1.)
        wait_for_projection(lambda: store.playback_feedback.pending(), 0)
        monkeypatch.setattr(playback_feedback, '_prepare', held_prepare)
        try:
            send(socket, first, 'OLAK-first', 10., 1)
            assert entered.wait(5)
            select(second, 'second-choice', 10.75)
            send(socket, second, 'OLAK-second', 11., 2)
            assert store.rec_ledger.album_playback_context()['browse'] == second
        finally:
            release.set()
        assert ctx.work.wait(5)
        wait_for_projection(lambda: store.playback_feedback.pending(), 0)
        responses = store.rec_ledger.evidence().records('response')
        starts = [(row['option_id'], row['at']) for row in responses if row['kind'] == 'start']
        listens = [dict(row) for row in store.conn.execute(
            'SELECT played_at,browser_listen_id,video_id FROM play_events WHERE account_id=? ORDER BY played_at',
            (account,))]
        record_property('observed', json.dumps({'saved_starts': starts, 'saved_listens': listens,
            'responses': responses, 'expected_starts': [[first, 10.], [second, 11.]]}))
        assert starts == [(first, 10.), (second, 11.)]
