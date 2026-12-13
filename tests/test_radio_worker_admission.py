"""Slow On Air preparation cannot occupy the foreground writer."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, current_thread

import pytest
from fastapi.testclient import TestClient

from tests.home_fixture_support import returning_listener
from tests.test_playlist_mirroring import MirrorClient, _playlist
from yt_playlist.web import radio_recording_playback
from yt_playlist.web.app import create_app
from yt_playlist.core.worker_coordinator import EVIDENCE


@pytest.fixture
def radio_app(store):
    returning_listener(store, 'radio')
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'first', 'second', 'third')
    app = create_app(store, lambda: {account: MirrorClient()}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        yield client, app.state.ctx.radio, playlist


@pytest.mark.parametrize('command', ['start', 'tune'])
@pytest.mark.parametrize('entrypoint', ['http', 'local'])
def test_explicit_launch_and_apply_do_not_wait_for_maintenance(radio_app, command, entrypoint):
    client, radio, playlist = radio_app
    if command == 'tune':
        assert radio.start(playlist_id=playlist)['ok']
    entered = [Event() for _ in range(3)]
    release = Event()

    def maintenance(index):
        entered[index].set()
        assert release.wait(10)

    # Reproduce the observed long library sync, plus a second held stream and
    # the independent listening-evidence drain. Neither Start nor Apply may
    # depend on any of them completing, for HTTP or ordinary service callers.
    pending = [radio.work.schedule(f'held-maintenance-{index}',
               lambda index=index: maintenance(index), parallel=True) for index in range(2)]
    pending.append(radio.work.schedule('held-evidence', lambda: maintenance(2), priority=EVIDENCE))
    try:
        assert all(event.wait(5) for event in entered)
        values = {'comfort': 1, 'theme': .5, 'energy': .5}
        with ThreadPoolExecutor(1) as requests:
            if entrypoint == 'http':
                data = {'playlist_id': playlist} if command == 'start' else values
                result = requests.submit(client.post, f'/radio/{command}', json=data).result(5).json()
            else:
                call = (lambda: radio.start(playlist_id=playlist)) if command == 'start' else lambda: radio.tune(values)
                result = requests.submit(call).result(5)
        assert result['ok']
        assert all(not future.done() for future in pending)
        assert radio.work.submit(lambda: 'foreground action').result(2) == 'foreground action'
    finally:
        release.set()
    for future in pending:
        future.result(5)


@pytest.mark.parametrize('source', ['recording', 'playlist'])
def test_launch_prepares_off_writer_and_duplicate_rejoins_one_session(
        radio_app, store, monkeypatch, source):
    client, radio, playlist = radio_app
    entered, release = Event(), Event()
    versioned_title = radio_recording_playback.versioned_title
    calls = []

    def held(*args, **kwargs):
        calls.append(current_thread().name)
        entered.set()
        assert release.wait(10)
        return versioned_title(*args, **kwargs)

    monkeypatch.setattr(radio_recording_playback, 'versioned_title', held)
    seed = store.radio_catalog.details(['first'])['first']['key']
    data = {'launch_id': 'one-launch', **({'recording_key': seed} if source == 'recording'
                                          else {'playlist_id': playlist})}
    before = len(store.playlists.get_playlists())
    with ThreadPoolExecutor(2) as requests:
        first = requests.submit(client.post, '/radio/start', json=data)
        try:
            assert entered.wait(5)
            repeated = requests.submit(client.post, '/radio/start', json=data)
            assert radio.work.submit(lambda: 'next action').result(2) == 'next action'
            assert radio.session is None
            assert len(store.playlists.get_playlists()) == before
        finally:
            release.set()
        first, repeated = first.result(10).json(), repeated.result(10).json()
    assert first['ok'] and repeated['ok']
    assert first['episode_id'] == repeated['episode_id']
    assert len(calls) == 1 and calls[0].startswith('worker-reader')
    assert len(store.playlists.get_playlists()) == before + 1
    expected = ['first'] if source == 'recording' else ['first', 'second', 'third']
    assert [entry['videoId'] for entry in first['entries']] == expected
    assert radio.persistence.load()['episode_id'] == first['episode_id']


def test_stop_during_detached_creation_prevents_session_adoption(radio_app, store, monkeypatch):
    client, radio, playlist = radio_app
    entered, release = Event(), Event()
    versioned_title = radio_recording_playback.versioned_title

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return versioned_title(*args, **kwargs)

    monkeypatch.setattr(radio_recording_playback, 'versioned_title', held)
    with ThreadPoolExecutor(1) as requests:
        started = requests.submit(client.post, '/radio/start', json={
            'playlist_id': playlist, 'launch_id': 'cancelled-launch'})
        try:
            assert entered.wait(5)
            assert client.post('/radio/stop', json={'launch_id': 'cancelled-launch'}).json()['ok']
            assert radio.work.submit(lambda: 'next action').result(2) == 'next action'
        finally:
            release.set()
        assert not started.result(10).json()['ok']
    assert radio.session is None
    assert radio.persistence.load() is None


def test_new_play_intent_during_creation_prevents_old_session_adoption(radio_app, monkeypatch):
    client, radio, playlist = radio_app
    entered, release = Event(), Event()
    versioned_title = radio_recording_playback.versioned_title

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return versioned_title(*args, **kwargs)

    monkeypatch.setattr(radio_recording_playback, 'versioned_title', held)
    with ThreadPoolExecutor(1) as requests:
        started = requests.submit(client.post, '/radio/start', json={'playlist_id': playlist})
        try:
            assert entered.wait(5)
            latest = radio.ctx.bridge.begin_playback_intent()
            assert radio.work.submit(lambda: 'next action').result(2) == 'next action'
        finally:
            release.set()
        assert not started.result(10).json()['ok']
    assert radio.ctx.bridge.playback_intent_current(latest)
    assert radio.session is None and radio.persistence.load() is None


def test_launch_publishes_on_air_identity_before_resolving_shared_sources(
        radio_app, store, tmp_path):
    from tests.test_local_source_storage import snapshot
    from yt_playlist.repos import track_sources

    client, radio, _ = radio_app
    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    local = store.conn.execute(
        "SELECT id,recording_id FROM track_sources WHERE local_id='local-file-0'").fetchone()
    with store.conn:
        track_sources.reassign(store.conn, 'first', local['recording_id'])
        store.conn.execute('UPDATE track_sources SET playback_preferred=(id=?) WHERE recording_id=?',
                           (local['id'], local['recording_id']))
    seed = next(row for row in store.radio_catalog.starter_library_tracks(600)
                if row['recording_id'] == local['recording_id'])
    started = client.post('/radio/start', json={'recording_key': seed['key']}).json()
    assert started['ok']
    entry, = started['entries']
    assert entry['recordingId'] == local['recording_id']
    assert entry['source'] == 'youtube' and entry['videoId'] == 'first'
    assert radio.persistence.load()['episode_id'] == started['episode_id']


@pytest.mark.parametrize('command', ['start', 'tune'])
def test_local_commands_use_the_same_reader_publication_boundary(radio_app, monkeypatch, command):
    _, radio, playlist = radio_app
    entered, release = Event(), Event()
    threads = []
    if command == 'start':
        owner, name = radio_recording_playback, 'versioned_title'
        invoke = lambda: radio.start(playlist_id=playlist)
    else:
        assert radio.start(playlist_id=playlist)['ok']
        owner, name = radio.session.candidates, 'for_tuning'
        invoke = lambda: radio.tune({'comfort': 1, 'theme': .5, 'energy': .5})
    prepare = getattr(owner, name)

    def held(*args, **kwargs):
        threads.append(current_thread().name)
        entered.set()
        assert release.wait(10)
        return prepare(*args, **kwargs)

    monkeypatch.setattr(owner, name, held)
    with ThreadPoolExecutor(1) as callers:
        pending = callers.submit(invoke)
        try:
            assert entered.wait(5)
            assert radio.work.submit(lambda: 'next action').result(2) == 'next action'
            assert radio.operation.acquire(blocking=False)
            radio.operation.release()
        finally:
            release.set()
        assert pending.result(10)['ok']
    assert threads and threads[0].startswith('worker-reader')


@pytest.mark.parametrize('stop', [False, True])
def test_tuning_prepares_off_writer_without_holding_playback(radio_app, store, monkeypatch, stop):
    client, radio, playlist = radio_app
    started = client.post('/radio/start', json={'playlist_id': playlist}).json()
    assert started['ok']
    s = radio.session
    before = store.playlists.device_playlist(s.local_id)
    entered, release = Event(), Event()
    for_tuning = s.candidates.for_tuning
    threads, requested = [], []

    def held(values):
        threads.append(current_thread().name)
        entered.set()
        assert release.wait(10)
        return for_tuning(values)

    monkeypatch.setattr(s.candidates, 'for_tuning', held)
    monkeypatch.setattr(radio.queue.directions, 'request', lambda session, **kw: requested.append(kw))
    # Apply must ask the independent stream jobs for new output. It must never
    # run the old all-stream calculation inside its own response boundary.
    monkeypatch.setattr(radio.policy, 'update_directions',
                        lambda *args, **kw: pytest.fail('Apply calculated all streams'))
    values = {'comfort': 1, 'theme': .5, 'energy': .5}
    with ThreadPoolExecutor(1) as requests:
        tuning = requests.submit(client.post, '/radio/tune', json=values)
        try:
            assert entered.wait(5)
            assert radio.work.submit(lambda: 'next action').result(2) == 'next action'
            assert radio.operation.acquire(blocking=False)
            radio.operation.release()
            assert store.playlists.device_playlist(s.local_id) == before
            # Real playback may advance during preparation. Adoption must use
            # that current occurrence and heard prefix, not an old snapshot.
            playing = client.post('/radio/rotate', json={
                'episode_id': s.episode_id, 'occurrence_id': before['entries'][1]['id']}).json()
            assert playing['ok'] and s.position == 1
            heard, current = list(s.heard), s.tracks[s.position]
            if stop:
                assert client.post('/radio/stop', json={'episode_id': s.episode_id}).json()['ok']
        finally:
            release.set()
        result = tuning.result(10).json()
    assert result['ok'] is not stop
    assert threads and threads[0].startswith('worker-reader')
    assert s.position == 1 and s.heard == heard and s.tracks[s.position] == current
    if stop:
        assert s.stop.is_set() and s.candidates.tuning != values
        assert store.playlists.device_playlist(s.local_id) == before
    else:
        assert s.candidates.tuning == values
        assert {'force': True} in requested
        assert radio.persistence.load()['tuning'] == values
        saved = store.playlists.device_playlist(s.local_id)
        assert [entry['id'] for entry in saved['entries'][:2]] == [entry['id'] for entry in before['entries'][:2]]
        assert before['entries'][2]['id'] not in {entry['id'] for entry in saved['entries']}
