"""Explicit tuning owns controls through admission and independent publication."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.radio_session_support import poc, play, wait_for_preparation
from tests.recommendation_support import seed_publication_subjects
from tests.store_fixture_support import _file_consumer_store, bounded_consumer_schema, native_sql_calls
from yt_playlist.core import activity
from yt_playlist.core.activity import WorkClosing
from yt_playlist.composition import vibes_access_composition
from yt_playlist.rec import account_growth, musical_character
from yt_playlist.web.routes import radio_session as routes


@pytest.fixture
def store(tmp_path, native_sql_calls):
    # Full policy population with actual concurrent readers and checkpoints.
    with bounded_consumer_schema((('house', 'House'),)) as schema:
        with _file_consumer_store(tmp_path, schema) as database:
            from yt_playlist.util.matching import identity_key

            pool = [{'key': identity_key(f'Song {i}', f'Artist {i}'),
                     'video_id': f'v{i}', 'title': f'Song {i}', 'artist': f'Artist {i}'}
                    for i in range(1, 33)]
            seed_publication_subjects(database, pool)
            details = database.radio_catalog.details([track['video_id'] for track in pool])
            # Control publication needs enough eligible candidates
            # at every requested setting. Unknown intensity cannot establish
            # Chill eligibility; musical evidence policy has its own cases.
            profile = {'version': musical_character.VERSION, 'vibes': {'intensity_fits': {
                'energize': {'score': .5, 'support': 1, 'source': 'audio_measurement'}}}}
            database._fixture_radio_pool = [
                {**track, **details[track['video_id']], 'musical': profile} for track in pool]
            yield database


def current(controller):
    session = controller.session
    return list(session.heard), session.observed_video, session.local_id


@pytest.mark.parametrize('access', [False, True])
def test_energy_admission_has_an_explicit_receipt_without_the_full_journey(poc, monkeypatch, caplog, access):
    controller, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    before = current(controller)
    monkeypatch.setattr(account_growth, 'retained_access', lambda store, area: access)
    monkeypatch.setattr(vibes_access_composition, 'allowed', lambda *args: access)
    monkeypatch.setattr(account_growth, 'view', lambda *args, **kwargs: pytest.fail('Full journey read'))
    app = FastAPI()
    app.include_router(routes.build(controller.ctx))
    values = {'comfort': .1, 'theme': .9, 'energy': .2}
    with caplog.at_level('INFO'), TestClient(app) as client:
        result = client.post('/radio/tune', json=values).json()
        assert result['ok'] is access
        if access:
            assert result['tuning'] == values
            assert client.get('/radio/status').json()['tuning'] == values
            assert controller.persistence.load()['tuning'] == values
            assert 'Radio tuning admitted' in caplog.text
        else:
            assert result['tune_reason'] == 'energy_locked'
            assert controller.status()['tuning'] == {'comfort': .5, 'theme': .5, 'energy': .5}
            assert 'reason=energy_locked' in caplog.text
    wait_for_preparation(controller)
    assert current(controller) == before
    assert controller.ctx.bridge.now_playing is None


@pytest.mark.parametrize('changed', [
    ('comfort',), ('theme',), ('energy',), ('comfort', 'theme'), ('comfort', 'energy'),
    ('theme', 'energy'), ('comfort', 'theme', 'energy'),
])
def test_tuning_publishes_controls_and_each_stream_without_playback_confirmation(poc, changed):
    controller, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    before = current(controller)
    edited = {'comfort': .1, 'theme': .9, 'energy': .2}
    values = {axis: value if axis in changed else .5 for axis, value in edited.items()}
    result = controller.tune(values)
    assert result['ok'] and result['tuning'] == values
    wait_for_preparation(controller)
    branches = controller.status()['directions']
    assert len(branches) == 4
    assert all(not branch['filling'] and len(branch['tracks']) == 6 for branch in branches)
    assert len({branch['tracks'][0]['key'] for branch in branches}) == 4
    assert controller.persistence.load()['tuning'] == values
    assert current(controller) == before
    assert controller.ctx.bridge.now_playing is None


def test_completed_stream_is_selectable_while_another_stream_is_still_calculating(poc, monkeypatch):
    controller, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    entered, finished, release = threading.Event(), threading.Event(), threading.Event()
    prepare, publish = controller.listening.prepare_direction, controller.listening.publish_direction

    def held(session, slot, **options):
        if slot == 1:
            entered.set()
            assert release.wait(5)
        return prepare(session, slot, **options)

    def completed(session, result):
        adopted = publish(session, result)
        if result.slot == 0 and adopted:
            finished.set()
        return adopted

    monkeypatch.setattr(controller.listening, 'prepare_direction', held)
    monkeypatch.setattr(controller.listening, 'publish_direction', completed)
    try:
        assert controller.tune({'comfort': .1, 'theme': .5, 'energy': .5})['ok']
        assert entered.wait(3) and finished.wait(3)
        state = controller.status()
        branch = state['directions'][0]
        assert len(branch['tracks']) == 6
        chosen = controller.select(branch['id'], state['menu_id'], video_id=branch['tracks'][0]['video_id'])
        assert chosen['ok'] and chosen['entries'][0]['recordingKey'] == branch['tracks'][0]['key']
    finally:
        release.set()
    wait_for_preparation(controller)


def test_a_newer_tuning_request_supersedes_a_late_plan(poc, monkeypatch):
    controller, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    original = controller.session.directions
    before = current(controller)
    entered, release = threading.Event(), threading.Event()
    prepare = controller.recordings.prepare_tuning

    def held(*args):
        result = prepare(*args)
        entered.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(controller.recordings, 'prepare_tuning', held)
    with ThreadPoolExecutor(max_workers=2) as workers:
        serial = controller.reserve_tuning()
        first = workers.submit(controller.tune, {'comfort': .1, 'theme': .5, 'energy': .5}, serial=serial)
        try:
            assert entered.wait(3)
            # Admission happens before the reader worker, as on the HTTP route.
            # A busy worker must not retain ownership over a newer user Apply.
            serial = controller.reserve_tuning()
            second = workers.submit(controller.tune, {'comfort': .9, 'theme': .5, 'energy': .5}, serial=serial)
            assert controller.status()['menu_id'] == original.menu_id
        finally:
            release.set()
        assert not first.result(timeout=5)['ok']
        assert second.result(timeout=5)['ok']
    wait_for_preparation(controller)
    assert controller.session.directions is not original
    assert controller.persistence.load()['tuning']['comfort'] == .9
    assert current(controller) == before


@pytest.mark.parametrize('completed', [False, True])
def test_selection_during_tuning_admission_supersedes_that_apply(poc, completed):
    controller, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    serial = controller.reserve_tuning()
    state = controller.status()
    branch = state['directions'][2]
    assert controller.select(branch['id'], state['menu_id'])['ok']
    if completed:
        wait_for_preparation(controller)
    directions = controller.session.directions
    before = current(controller)
    assert not controller.tune({'comfort': .1, 'theme': .9, 'energy': .2}, serial=serial)['ok']
    assert controller.session.directions is directions and directions.active == branch['slot']
    assert current(controller) == before


@pytest.mark.parametrize('selection', ['unchanged', 'stale'])
def test_selection_without_a_new_choice_keeps_tuning_admission(poc, selection):
    controller, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    serial = controller.reserve_tuning()
    state = controller.status()
    branch = next(branch for branch in state['directions'] if branch['active'])
    result = controller.select(branch['id'], state['menu_id'] if selection == 'unchanged' else 'stale-menu')
    assert result['ok'] is (selection == 'unchanged')
    before = current(controller)
    values = {'comfort': .1, 'theme': .9, 'energy': .2}
    result = controller.tune(values, serial=serial)
    assert result['ok'] and result['tuning'] == values
    assert controller.persistence.load()['tuning'] == values
    wait_for_preparation(controller)
    assert current(controller) == before


@pytest.mark.parametrize('latest', ['tune', 'select'])
def test_route_admission_orders_selection_and_tuning_when_workers_overlap(poc, monkeypatch, latest):
    controller, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    state = controller.status()
    branch = state['directions'][2]
    before = current(controller)
    payloads = {'select': {'proposal_id': branch['id'], 'menu_id': state['menu_id']},
                'tune': {'comfort': .1, 'theme': .9, 'energy': .5}}
    entered = {action: threading.Event() for action in payloads}
    admitted = {action: threading.Event() for action in payloads}
    release = {action: threading.Event() for action in payloads}
    from yt_playlist.controllers.radio_commands import RadioCommands

    def admission(action, command):
        def run(*args, **kwargs):
            result = command(*args, **kwargs)
            admitted[action].set()
            return result
        return run

    def hold(action, command):
        def run(*args, **kwargs):
            entered[action].set()
            assert release[action].wait(5)
            return command(*args, **kwargs)
        return run

    for action in payloads:
        monkeypatch.setattr(controller, action, hold(action, getattr(controller, action)))
        method = 'admit_tuning' if action == 'tune' else 'admit_select'
        monkeypatch.setattr(RadioCommands, method, admission(action, getattr(RadioCommands, method)))
    app = FastAPI()
    app.include_router(routes.build(controller.ctx))
    earlier = 'select' if latest == 'tune' else 'tune'
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as workers:
        def send(action):
            return client.post(f'/radio/{action}', json=payloads[action]).json()

        try:
            first = workers.submit(send, earlier)
            assert entered[earlier].wait(5)
            second = workers.submit(send, latest)
            assert admitted[latest].wait(5)
            release['select'].set()
            selection = (first if earlier == 'select' else second).result(timeout=5)
            release['tune'].set()
            tuning = (first if earlier == 'tune' else second).result(timeout=5)
        finally:
            for gate in release.values():
                gate.set()
    if latest == 'tune':
        assert not selection['ok']
        assert tuning['ok'] and tuning['tuning'] == payloads['tune']
        assert controller.persistence.load()['tuning'] == payloads['tune']
    else:
        assert selection['ok']
        assert not tuning['ok'] and tuning['tune_reason'] == 'superseded'
        assert controller.status()['tuning'] == state['tuning']
        assert controller.session.directions.active == branch['slot']
    wait_for_preparation(controller)
    assert current(controller) == before


@pytest.mark.parametrize('failure', ['cancelled', 'metadata_changed'])
def test_unfinished_tuning_keeps_old_state_and_completed_work_survives_new_metadata(poc, monkeypatch, failure):
    controller, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    source, original = controller.session.candidates, controller.session.directions
    before = current(controller)
    prepare, calls = controller.recordings.prepare_tuning, []

    def unfinished(*args):
        result = prepare(*args)
        calls.append(1)
        if failure == 'cancelled':
            if result is not None and not result[2]:
                result[1].close()
            raise WorkClosing('controlled cancellation')
        controller.learn_duration('v2', 242)
        return result

    monkeypatch.setattr(controller.recordings, 'prepare_tuning', unfinished)
    result = controller.tune({'comfort': .1, 'theme': .9, 'energy': .2})
    assert result['ok'] is (failure == 'metadata_changed')
    assert calls == [1]
    assert (controller.session.candidates is source) is (failure == 'cancelled')
    assert (controller.session.directions is original) is (failure == 'cancelled')
    wait_for_preparation(controller)
    assert current(controller) == before


@pytest.mark.parametrize('save_fails', [False, True])
def test_completed_tuning_is_durable_and_same_values_repair_a_failed_save(poc, monkeypatch, save_fails):
    controller, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    values = {'comfort': .1, 'theme': .9, 'energy': .5}
    save = controller.persistence.checkpoints.save

    def expired_save(*args, **kwargs):
        # Completion must save even when the request's disposable deadline ends
        # after publication. Restore the context in the same writer invocation.
        token = activity._DEADLINE.set(time.monotonic() - 1)
        try:
            return save(*args, **kwargs)
        finally:
            activity._DEADLINE.reset(token)

    if save_fails:
        def failed(*args, **kwargs):
            raise RuntimeError('checkpoint write failed')
        monkeypatch.setattr(controller.persistence.checkpoints, 'save', failed)
        with pytest.raises(RuntimeError, match='checkpoint write failed'):
            controller.tune(values)
        assert controller.status()['tuning'] == values
        assert controller.persistence.load()['tuning'] != values
    monkeypatch.setattr(controller.persistence.checkpoints, 'save', expired_save)
    result = controller.tune(values)
    assert result['ok']
    wait_for_preparation(controller)
    assert controller.persistence.load()['tuning'] == values
    controller.stop_workers()
    restored = type(controller)(controller.ctx)
    try:
        assert restored.join()['tuning'] == values
    finally:
        restored.stop_workers()


def test_new_session_during_tuning_admission_supersedes_that_apply(poc):
    controller, *_ = poc
    assert controller.session is None
    serial = controller.reserve_tuning()
    assert controller.start()['ok']
    play(controller, 'v2')
    source, original = controller.session.candidates, controller.session.directions
    result = controller.tune({'comfort': .1, 'theme': .9, 'energy': .2}, serial=serial)
    assert not result['ok'] and result['tune_reason'] == 'superseded'
    assert controller.session.candidates is source and controller.session.directions is original
    assert controller.status()['tuning'] == {'comfort': .5, 'theme': .5, 'energy': .5}


def test_unloaded_saved_session_can_restore_for_its_reserved_tuning(poc):
    controller, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    controller.stop_workers()
    controller._persist(controller.session)
    restored = type(controller)(controller.ctx)
    controller.ctx.radio = restored
    try:
        serial = restored.reserve_tuning()
        values = {'comfort': .1, 'theme': .9, 'energy': .2}
        result = restored.tune(values, serial=serial)
        assert result['ok'] and result['tuning'] == values
        wait_for_preparation(restored)
        assert restored.persistence.load()['tuning'] == values
        assert restored.session.local_id == controller.session.local_id
    finally:
        restored.stop_workers()


def test_saved_session_presence_is_independent_of_provider_output_but_stop_is_explicit(poc, monkeypatch):
    controller, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    values = {'comfort': .1, 'theme': .9, 'energy': .2}
    assert controller.tune(values)['ok']
    wait_for_preparation(controller)
    controller.stop_workers()
    controller._persist(controller.session)
    restored = type(controller)(controller.ctx)
    checkpoint = restored.persistence.load()
    bridge = controller.ctx.bridge
    bridge.disconnect()
    for presence in (None, {'video_id': 'unrelated', 'paused': True, 'position': 30}):
        monkeypatch.setattr(bridge, 'now_playing', presence)
        state = restored.state()
        assert state['active'] and not state['stopped']
        assert state['tuning'] == values
        assert restored.session is None
        assert restored.persistence.load() == checkpoint
    stopped = controller.stop()
    assert stopped['ok'] and stopped['stopped'] and not stopped['active']
    assert controller.work.wait(10)
    state = restored.state()
    assert state['stopped'] and not state['active'] and state['tuning'] == values
