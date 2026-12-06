"""Existing audible-time outcomes through the ordinary extension WebSocket."""
from contextlib import contextmanager
from threading import Event
import json

import pytest
from fastapi.testclient import TestClient

from tests.home_fixture_support import without_metadata_providers
from tests.test_music_search import wait_for_projection
from yt_playlist.core import updatecheck
from yt_playlist.web.app import create_app
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN


pytestmark = pytest.mark.usefixtures('without_metadata_providers')
VIDEO, OTHER = 'a1234567890', 'b1234567890'


@contextmanager
def observed_app(store, monkeypatch):
    clock, sequence = [1000.], [0]
    monkeypatch.setattr(updatecheck, 'is_dev_install', lambda: True)
    account = store.accounts.upsert_account('Main', None, True)
    app = create_app(store, dict, now_fn=lambda: clock[0], background_work=False)
    with TestClient(app, base_url='http://localhost') as http:
        with http.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
            def send(at, body, *, settled=True):
                clock[0] = at
                ws.send_json({'brandId': '', 'brandKnown': True, **body})
                # A following ordinary health frame is a receive-loop fence.
                # It does not project listening data or manually drain the journal.
                sequence[0] += 1
                ws.send_json({'type': 'sensor-health', 'healthy': True,
                              'ytmTabs': sequence[0], 'respondingTabs': 1})
                wait_for_projection(
                    lambda: (app.state.ctx.bridge.sensor_health or {}).get('ytm_tabs'), sequence[0])
                if settled:
                    assert app.state.ctx.work.wait(5)
                    wait_for_projection(store.playback_feedback.pending, 0)

            def play(at=1000., listen='first', video=VIDEO):
                send(at, {'type': 'play', 'videoId': video,
                    'title': 'Song' if video == VIDEO else 'Other song', 'artist': 'Artist',
                    'videoVerified': True, 'metadataVerified': True, 'outputReady': True,
                    'paused': False, 'listeningId': listen})

            def measure(seconds, *, at=1010., listen='first', audible=True, **extra):
                send(at, {'type': 'pevent', 'kind': 'listening', 'videoId': VIDEO,
                    'listeningId': listen, 'audibleSeconds': seconds,
                    'audibleInterval': audible, **extra})

            yield play, measure, send, app, account


def rows(store):
    return [dict(row) for row in store.conn.execute('''
        SELECT account_id,video_id,played_at,browser_listen_id,audible_s
        FROM play_events ORDER BY played_at,id''')]


def test_socket_counters_ignore_retries_muted_intervals_and_wrong_bindings(
        file_backed_store, monkeypatch, record_property):
    store = file_backed_store
    with observed_app(store, monkeypatch) as (play, measure, _send, _app, _account):
        play()
        for seconds in (2.5, 2.5, 1):
            measure(seconds)
        assert [row['audible_s'] for row in rows(store)] == [2.5]
        measure(10, audible=False)
        measure(12)
        assert [row['audible_s'] for row in rows(store)] == [4.5]
        for extra in ({'listen': 'other-listen'}, {'videoId': OTHER},
                      {'brandId': 'other-account'}, {'brandKnown': False}):
            measure(300, **extra)
        assert [row['audible_s'] for row in rows(store)] == [4.5]
        assert not store.conn.execute("SELECT 1 FROM player_events WHERE kind='listening'").fetchone()
        record_property('saved_listens', json.dumps(rows(store)))


def test_socket_repeated_song_keeps_separate_durations_and_unknown_history(
        file_backed_store, monkeypatch, record_property):
    store = file_backed_store
    with observed_app(store, monkeypatch) as (play, measure, send, app, account):
        play()
        measure(7.5)
        send(1020., {'type': 'pevent', 'kind': 'ended', 'videoId': VIDEO, 'outputEnded': True})
        play(1021., 'second')
        measure(3, listen='second', at=1025.)
        assert [row['audible_s'] for row in rows(store)] == [7.5, 3]
        measure(8, at=1026.)
        assert [row['audible_s'] for row in rows(store)] == [8, 3]
        key = store.tracks.identity_key_for_video(VIDEO)
        app.state.ctx.work.command(store.history.import_play_events, account, [(key, VIDEO, 500.)])
        assert [row['audible_s'] for row in rows(store)] == [None, 8, 3]
        record_property('saved_listens', json.dumps(rows(store)))


@pytest.mark.parametrize('retry_original', [False, True], ids=['rapid-return', 'delayed-start-retry'])
def test_socket_return_or_retry_preserves_the_actual_listen_identity(
        file_backed_store, monkeypatch, record_property, retry_original):
    store = file_backed_store
    with observed_app(store, monkeypatch) as (play, measure, _send, _app, _account):
        play()
        measure(.5, at=1000.5)
        play(1001., 'other', OTHER)
        if retry_original:
            play(1010., 'first')
            measure(.75, at=1010.25)
            expected = [(1000., 'first', .75)]
        else:
            play(1001.5, 'second')
            measure(.25, listen='second', at=1001.75)
            expected = [(1000., 'first', .5), (1001.5, 'second', .25)]
        actual = [(row['played_at'], row['browser_listen_id'], row['audible_s'])
                  for row in rows(store) if row['video_id'] == VIDEO]
        assert actual == expected
        record_property('saved_listens', json.dumps(rows(store)))


def test_socket_reconnected_counter_retains_time_and_rejects_the_departed_document(
        file_backed_store, monkeypatch, record_property):
    store = file_backed_store
    with observed_app(store, monkeypatch) as (play, measure, _send, _app, _account):
        play()
        measure(5)
        play(1010., 'reconnected-document')
        measure(2, listen='reconnected-document')
        assert [row['audible_s'] for row in rows(store)] == [7]
        measure(400)
        assert [row['audible_s'] for row in rows(store)] == [7]
        record_property('saved_listens', json.dumps(rows(store)))


@pytest.mark.parametrize('value', [None, -1, True, '12', float('nan'), float('inf')])
def test_socket_invalid_duration_preserves_an_unknown_measurement(
        file_backed_store, monkeypatch, value):
    store = file_backed_store
    with observed_app(store, monkeypatch) as (play, measure, _send, _app, _account):
        play()
        measure(value)
        assert [row['audible_s'] for row in rows(store)] == [None]


def test_socket_queued_measurements_keep_order_after_the_live_worker_resumes(
        file_backed_store, monkeypatch, record_property):
    from yt_playlist.core import playback_feedback

    store = file_backed_store
    entered, release = Event(), Event()
    prepare = playback_feedback._prepare

    def held_prepare(subject, row):
        if row['kind'] == 'live':
            entered.set()
            assert release.wait(20)
        return prepare(subject, row)

    monkeypatch.setattr(playback_feedback, '_prepare', held_prepare)
    with observed_app(store, monkeypatch) as (_play, _measure, send, app, _account):
        try:
            send(1000., {'type': 'play', 'videoId': VIDEO, 'title': 'Song',
                'artist': 'Artist', 'videoVerified': True, 'metadataVerified': True,
                'outputReady': True, 'paused': False, 'listeningId': 'first'}, settled=False)
            assert entered.wait(5)
            for at, seconds, audible in ((1001., 3, True), (1002., 8, False),
                                          (1003., 10, True), (1004., 10, True)):
                send(at, {'type': 'pevent', 'kind': 'listening', 'videoId': VIDEO,
                    'listeningId': 'first', 'audibleSeconds': seconds,
                    'audibleInterval': audible}, settled=False)
            assert rows(store) == []
            assert store.playback_feedback.pending() == 5
        finally:
            release.set()
        assert app.state.ctx.work.wait(5)
        wait_for_projection(store.playback_feedback.pending, 0)
        assert [row['audible_s'] for row in rows(store)] == [5]
        record_property('saved_listens', json.dumps(rows(store)))
