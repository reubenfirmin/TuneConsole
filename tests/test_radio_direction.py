"""App-owned direction choices, tuning, occurrence history and stream decay."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from tests.radio_session_support import poc, play, wait_for_preparation
from yt_playlist.web.radio_session import PlaylistRadio


def future(controller):
    session = controller.session
    return session.tracks[session.position + 1:]


def test_latest_direction_choice_updates_only_the_unplayed_future(poc):
    controller, _, _, _, _ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    session = controller.session
    heard, current = list(session.heard), session.tracks[session.position]
    for slot in (1, 2):
        state = controller.status()
        branch = state['directions'][slot]
        head = branch['tracks'][0]['video_id']
        assert controller.select(branch['id'], state['menu_id'])['ok']
        wait_for_preparation(controller)
        assert session.directions.active == slot
        assert future(controller)[0]['video_id'] == head
        assert session.heard == heard and session.tracks[session.position] == current
    assert controller.ctx.bridge.now_playing is None


@pytest.mark.parametrize('failure', ['rejected', 'lost_response'])
def test_provider_write_failure_does_not_reject_the_selected_recording(poc, monkeypatch, failure):
    controller, remote, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    session = controller.session
    heard = list(session.heard)
    state = controller.status()
    branch = state['directions'][2]
    head = branch['tracks'][0]
    attempted = Event()

    def unavailable(*args, **kwargs):
        attempted.set()
        if failure == 'lost_response':
            raise RuntimeError('response lost')
        return {'status': 'STATUS_FAILED'}

    monkeypatch.setattr(remote, 'add_playlist_items', unavailable)
    assert controller.select(branch['id'], state['menu_id'])['ok']
    # Provider reconciliation can keep retrying independently. Check the app's
    # committed choice while that work is outstanding, without draining it.
    assert attempted.wait(3), 'The provider failure must exercise the real mirror worker'
    # Saved selection is authoritative. A provider write cannot manufacture a
    # musical rejection, advance the slot or silently choose another recording.
    assert future(controller)[0]['key'] == head['key']
    assert session.directions.active == 2
    assert session.heard == heard
    assert head['key'] not in session.rejected
    assert session.directions.feedback == {}
    assert controller.ctx.bridge.now_playing is None


def test_tuning_preserves_current_history_choices_and_staggered_decay(poc):
    controller, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    session = controller.session
    before = (list(session.heard), dict(session.choices), session.observed_video)
    controls = {'comfort': .1, 'theme': .9, 'energy': .2}
    assert controller.tune(controls)['ok']
    wait_for_preparation(controller)
    assert session.candidates is session.directions.candidates
    assert controller.status()['tuning'] == controls
    assert (session.heard, session.choices, session.observed_video) == before
    assert controller.ctx.bridge.now_playing is None
    saved = controller.persistence.load()
    assert saved['tuning'] == controls
    assert len(set(saved['directions']['decay'].values())) == 3


def test_occurrence_rotation_during_tuning_keeps_the_new_current_song(poc, monkeypatch):
    controller, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v1')
    session = controller.session
    next_entry = controller.recordings.entries(session, position=1, count=1)[0]
    entered, release = Event(), Event()
    prepare = controller.recordings.prepare_tuning

    def held(*args):
        prepared = prepare(*args)
        entered.set()
        assert release.wait(5)
        return prepared

    monkeypatch.setattr(controller.recordings, 'prepare_tuning', held)
    with ThreadPoolExecutor(max_workers=1) as workers:
        result = workers.submit(controller.tune, {'comfort': .1, 'theme': .9, 'energy': .2})
        try:
            assert entered.wait(3)
            rotated = controller.rotate_recording(session.episode_id, next_entry['occurrenceId'])
            assert rotated['ok'] and rotated['changed']
        finally:
            release.set()
        assert result.result(timeout=5)['ok']
    wait_for_preparation(controller)
    assert [track['video_id'] for track in session.heard] == ['v1', 'v2']
    assert session.tracks[session.position]['video_id'] == 'v2'
    assert PlaylistRadio(controller.ctx).bootstrap()['state']['history'] == controller.status()['history']


@pytest.mark.parametrize('rejoin', [False, True])
def test_removed_occurrence_cannot_replace_the_committed_future(poc, rejoin):
    controller, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    session = controller.session
    removed = controller.recordings.entries(session, position=2, count=1)[0]
    state = controller.status()
    branch = state['directions'][2]
    assert controller.select(branch['id'], state['menu_id'])['ok']
    wait_for_preparation(controller)
    if rejoin:
        controller.stop_workers()
        controller = PlaylistRadio(controller.ctx)
        assert controller.join()['active']
        wait_for_preparation(controller)
    before = controller.status()
    assert not controller.rotate_recording(session.episode_id, removed['occurrenceId'])['ok']
    after = controller.status()
    assert after['tracks'] == before['tracks'] and after['history'] == before['history']
    assert after['active'] and after['position'] == before['position']


def test_tuning_keeps_the_selected_stream_and_decay_deadlines(poc):
    controller, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    state = controller.status()
    branch = state['directions'][2]
    assert controller.select(branch['id'], state['menu_id'])['ok']
    wait_for_preparation(controller)
    deadlines = dict(controller.session.directions.decay)
    assert controller.tune({'comfort': .1, 'theme': .9, 'energy': .2})['ok']
    wait_for_preparation(controller)
    assert controller.session.directions.active == 2
    assert controller.session.directions.decay == deadlines
    assert controller.session.tracks[controller.session.position]['video_id'] == 'v2'


def test_tuning_keeps_an_explicit_song_and_its_skipped_prefix(poc):
    controller, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    state = controller.status()
    branch = state['directions'][2]
    song = branch['tracks'][2]
    selected = controller.select(branch['id'], state['menu_id'], song['video_id'])
    assert selected['ok']
    occurrence = selected['entries'][0]['occurrenceId']
    excluded = set(controller.session.directions.continuation_excluded)
    assert {track['key'] for track in branch['tracks'][:2]} <= excluded
    assert controller.tune({'comfort': .1, 'theme': .5, 'energy': .2})['ok']
    wait_for_preparation(controller)
    entries = controller.recordings.entries(controller.session)
    assert any(entry['occurrenceId'] == occurrence for entry in entries)
    assert future(controller)[0]['key'] == song['key']
    assert controller.session.directions.continuation_excluded >= excluded


@pytest.mark.parametrize('retuned', [False, True])
def test_bootstrap_preserves_staggered_decay_progress(poc, retuned):
    controller, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    if retuned:
        assert controller.tune({'comfort': .1, 'theme': .9, 'energy': .2})['ok']
        wait_for_preparation(controller)
    controller._persist(controller.session)
    current = controller.status()['directions']
    restored = PlaylistRadio(controller.ctx).bootstrap()['state']['directions']
    assert [(branch['decay_remaining'], branch['decay_total']) for branch in restored] == [
        (branch['decay_remaining'], branch['decay_total']) for branch in current]
    assert len({branch['decay_remaining'] for branch in restored if not branch['active']}) == 3
