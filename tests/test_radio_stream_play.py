"""Stream-song choices start after confirmed addition; queue cleanup follows safely."""
import json
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.radio_session_support import (
    completed_poc as poc, completed_radio_schema, completed_radio_store, play,
    controlled_radio_checkpoints, run_monitor,
)
from tests.store_fixture_support import without_query_timing
from yt_playlist.core.rec_model_policy import CHOICE_SUPPORT_SURFACE
from yt_playlist.core.playback_feedback import drain
from yt_playlist.rec import choice_evidence, recurring_choice_fit, recurring_choices
from yt_playlist.rec.radio_directions import DEPTH
from yt_playlist.web import radio_persistence
from yt_playlist.web.routes import radio_session as radio_routes


pytestmark = pytest.mark.usefixtures('without_query_timing', 'controlled_radio_checkpoints')


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    """These controllers and route-only apps have no periodic application jobs."""


@pytest.mark.parametrize('song_click', [False, True])
def test_recurring_switch_uses_heading_choices_with_visible_destinations(poc, monkeypatch, song_click):
    controller, *_ = poc
    store = controller.ctx.store
    monkeypatch.setattr(recurring_choices, 'track_cues', lambda track, _: {track['video_id']: 1.})
    assert controller.start()['ok']
    play(controller, 'v2')
    directions = controller.session.directions
    now = controller.ctx.now_fn()
    directions.recurring_offer = directions.menu_id, recurring_choices.context(now, 'UTC'), None, {}
    assert controller.seen(directions.menu_id)['ok']
    branches = directions.public([], transition=controller.session.transition)
    alternatives = [branch for branch in branches if not branch['active']]
    chosen, comparator = alternatives[:2]
    for branch in (chosen, comparator):
        choice_evidence.respond(store, directions.exposure_id, 'visible', now,
                                option_id=branch['id'], visible=[branch['id']])
    video = chosen['tracks'][1]['video_id'] if song_click else None
    assert controller.select(chosen['id'], directions.menu_id, video)['ok']
    while store.playback_feedback.pending():
        assert controller.work.command(drain, store, limit=128)
    ledger = store.rec_ledger.evidence()
    rows = recurring_choice_fit.observations(ledger.records('opportunity'), ledger.records('response'),
                                            now + 1, attribution=3600, since=now)['radio_switch']
    if song_click:
        event = ledger.get('response', f"{directions.exposure_id}:choice:{chosen['id']}")
        assert event['details']['video_id'] == video
        assert rows == []
    else:
        choice, = rows
        assert choice.options[choice.selected][1] == {chosen['tracks'][0]['video_id']: 1.}


@pytest.mark.parametrize('slot,index', [(0, 0), (0, 2), (1, 1), (3, DEPTH - 1)])
def test_song_play_confirms_saved_target_before_navigation_and_refills_stream(poc, slot, index):
    c, remote, frames, *_ = poc
    c.start()
    play(c, 'v2')
    state = c.status()
    branch = state['directions'][slot]
    target = branch['tracks'][index]['video_id']
    continuation = [t['video_id'] for t in branch['tracks'][index:]]
    skipped = {t['video_id'] for t in branch['tracks'][:index]}
    heard = list(c.session.heard)
    assert c.seen(state['menu_id'])['ok']
    c.ctx.bridge.auto_adopt = False
    assert c.select(branch['id'], state['menu_id'], target)['ok']
    assert len(frames) == 1 and remote.ids == ['v1', 'v2', 'v3']
    c.advance(c.session)
    assert remote.ids == ['v1', 'v2', target]
    assert len(frames) == 2, 'Confirmed saved contents must not wait for the old native queue'
    assert not c.status()['updating']
    c.ctx.bridge.native_ids = list(remote.ids)
    c.advance(c.session)
    assert len(frames) == 2
    assert frames[-1]['url'].endswith(f'v={target}&list=PLSESSION')
    assert frames[-1]['continuation'] is True
    assert c.session.directions.active == slot
    future = c.session.directions.slots[slot]['tracks']
    assert len(future) == DEPTH
    assert [t['video_id'] for t in future[:len(continuation)]] == continuation
    assert not skipped & {t['video_id'] for t in future}
    assert c.session.heard == heard, 'Choosing a future song must not manufacture listened history'
    c.advance(c.session)
    assert len(frames) == 2, 'Waiting for the navigation heartbeat must not repeat navigation'
    store = c.ctx.store
    while store.playback_feedback.pending():
        assert c.work.command(drain, store, limit=128)
    choice_evidence.compile_report(store, c.ctx.now_fn() + 1)
    assert store.rec_proposals.get_proposals(CHOICE_SUPPORT_SURFACE)['tracks'] == {}
    c.ctx.bridge.auto_adopt = True
    play(c, target)
    assert c.status()['ahead'] == 1
    assert remote.ids[:3] == ['v1', 'v2', target]
    assert remote.ids[3] == future[1]['video_id']
    play(c, future[1]['video_id'])
    while store.playback_feedback.pending():
        assert c.work.command(drain, store, limit=128)
    choice_evidence.compile_report(store, c.ctx.now_fn() + 1)
    assert set(store.rec_proposals.get_proposals(CHOICE_SUPPORT_SURFACE)['tracks']) == {
        store.tracks.identity_key_for_video(target)}


@pytest.mark.parametrize('replacement', ['another-song', 'heading', 'external-playback', 'stop'])
def test_a_later_choice_or_stop_supersedes_a_song_handoff(poc, replacement):
    c, remote, frames, *_ = poc
    c.start()
    play(c, 'v2')
    state = c.status()
    first, latest = state['directions'][1:3]
    c.select(first['id'], state['menu_id'], first['tracks'][2]['video_id'])
    c.ctx.bridge.auto_adopt = False
    def supersede_during_write():
        if replacement == 'stop':
            c.stop()
        elif replacement == 'external-playback':
            c.ctx.bridge.begin_playback_intent()
        else:
            assert c.select(latest['id'], state['menu_id'],
                            latest['tracks'][1]['video_id'] if replacement == 'another-song' else None)['ok']

    remote.after_add = supersede_during_write
    c.advance(c.session)
    remote.after_add = lambda: None
    c.ctx.bridge.auto_adopt = True
    c.advance(c.session)
    if replacement == 'another-song':
        assert len(frames) == 2
        assert frames[-1]['url'].endswith(f"v={latest['tracks'][1]['video_id']}&list=PLSESSION")
    else:
        assert len(frames) == 1


@pytest.mark.parametrize('active_edit', [False, True])
def test_checkpoint_restores_queue_work_without_replaying_a_thumbnail_click(poc, active_edit):
    c, remote, frames, *_ = poc
    c.start()
    play(c, 'v2')
    state = c.status()
    branch = state['directions'][1]
    c.select(branch['id'], state['menu_id'], branch['tracks'][2]['video_id'])
    if active_edit:
        remote.after_add = lambda: setattr(remote, 'fail_read', True)
        with pytest.raises(RuntimeError, match='Read response lost'):
            c.advance(c.session)
        remote.after_add = lambda: None
    saved = json.loads(radio_persistence.encode(c.session))
    assert 'play' not in (saved['requested_direction'] or {})
    assert 'play' not in (saved['replacement'] or {})
    restored = radio_persistence.restore(saved, remote, c.session.identity, c.session.candidates)
    assert not restored.requested_direction or not restored.requested_direction.get('play')
    assert not restored.replacement or restored.replacement.play is None
    c.session = restored
    c.ctx.bridge.auto_adopt = True
    c.advance(restored)
    assert len(frames) == 1


def test_unavailable_explicit_song_does_not_play_a_different_song(poc):
    c, remote, frames, *_ = poc
    c.start()
    play(c, 'v2')
    state = c.status()
    branch = state['directions'][1]
    target = branch['tracks'][2]['video_id']
    add = remote.add_playlist_items

    def reject(playlist, ids):
        if ids == [target]:
            return {'status': 'STATUS_FAILED'}
        return add(playlist, ids)

    remote.add_playlist_items = reject
    assert c.select(branch['id'], state['menu_id'], target)['ok']
    c.advance(c.session)
    assert len(frames) == 1
    assert target not in remote.ids
    assert 'could not be added' in c.status()['selection_error']


def test_song_click_during_saved_confirmation_prevents_the_older_handoff(poc):
    c, remote, frames, *_ = poc
    c.start()
    play(c, 'v2')
    state = c.status()
    first, latest = state['directions'][1:3]
    c.select(first['id'], state['menu_id'], first['tracks'][2]['video_id'])
    superseded = False

    def choose_during_confirmation():
        nonlocal superseded
        if not superseded:
            superseded = True
            assert c.select(latest['id'], state['menu_id'], latest['tracks'][1]['video_id'])['ok']

    remote.after_add = choose_during_confirmation
    c.advance(c.session)
    assert superseded
    assert len(frames) == 1, 'The superseded request must not navigate during saved confirmation'
    c.advance(c.session)
    assert len(frames) == 2
    assert frames[-1]['url'].endswith(f"v={latest['tracks'][1]['video_id']}&list=PLSESSION")
    assert remote.ids == ['v1', 'v2', latest['tracks'][1]['video_id']]


def test_song_handoff_uses_confirmed_readbacks_without_refreshing_the_old_queue(poc, monkeypatch):
    c, remote, frames, *_ = poc
    c.start()
    play(c, 'v2')
    state = c.status()
    branch = state['directions'][1]
    target = branch['tracks'][2]['video_id']
    reads = []
    read = remote.get_playlist

    def count_read(*args, **kwargs):
        reads.append(tuple(remote.ids))
        return read(*args, **kwargs)

    monkeypatch.setattr(remote, 'get_playlist', count_read)
    navigate = c.playback.navigate

    def handoff(*args, **kwargs):
        assert reads == [('v1', 'v2', 'v3'), ('v1', 'v2', 'v3', target)]
        assert not c.ctx.bridge.requests, 'A fresh matching player must not wait for repeated browser observations'
        return navigate(*args, **kwargs)

    monkeypatch.setattr(c.playback, 'navigate', handoff)
    c.ctx.bridge.requests.clear()
    c.ctx.bridge.auto_adopt = False
    c.select(branch['id'], state['menu_id'], target)
    c.advance(c.session)
    assert len(frames) == 2


@pytest.mark.parametrize('change', ['stale-observer', 'stale-heartbeat', 'song-change'])
def test_song_handoff_refreshes_playback_when_confirmation_outlives_its_sample(poc, monkeypatch, change):
    import time

    c, remote, frames, *_ = poc
    c.start()
    play(c, 'v2')
    state = c.status()
    branch = state['directions'][1]
    target = branch['tracks'][2]['video_id']
    observations = []
    observe = c.listening.observe

    def changed_during_add():
        if change == 'stale-observer':
            c.session.browser_seen_at = time.monotonic() - 9
        elif change == 'stale-heartbeat':
            c.ctx.bridge.now_playing_seen_at = time.monotonic() - 9
        else:
            c.ctx.bridge.now_playing.update(video_id='v3')

    def observe_before_handoff(session):
        if len(frames) == 1 and target in remote.ids:
            observations.append(change)
        return observe(session)

    remote.after_add = changed_during_add
    monkeypatch.setattr(c.listening, 'observe', observe_before_handoff)
    c.select(branch['id'], state['menu_id'], target)
    c.advance(c.session)
    assert observations == [change], 'A changed or stale player must be observed again before handoff'
    assert len(frames) == 2
    if change == 'song-change':
        assert remote.ids == ['v1', 'v2', 'v3', target]
        assert 'v3' in [t['video_id'] for t in c.session.heard]
    else:
        assert remote.ids == ['v1', 'v2', target]


@pytest.mark.parametrize('failure', ['none', 'lost-response', 'lost-read', 'rejected'])
def test_song_starts_before_old_future_cleanup_and_cleanup_survives_failures(poc, monkeypatch, failure):
    import time

    c, remote, frames, *_ = poc
    c.start()
    play(c, 'v2')
    state = c.status()
    branch = state['directions'][1]
    target = branch['tracks'][2]['video_id']
    remove = remote.remove_playlist_items
    cleanup = []

    def finish_cleanup(*args):
        cleanup.append(list(frames))
        # Model Music starting the selected song while the independent removal
        # is still in flight, before the next observer sample can see it.
        c.ctx.bridge.now_playing = {'video_id': target, 'playlist_ytm_id': 'PLSESSION',
                                   'paused': False, 'position': 30, 'duration': 300}
        c.ctx.bridge.now_playing_seen_at = time.monotonic()
        if failure == 'rejected' and len(cleanup) == 1:
            return {'status': 'STATUS_FAILED'}
        result = remove(*args)
        if failure == 'lost-response' and len(cleanup) == 1:
            raise RuntimeError('Cleanup response lost')
        if failure == 'lost-read' and len(cleanup) == 1:
            remote.fail_read = True
        return result

    monkeypatch.setattr(remote, 'remove_playlist_items', finish_cleanup)
    c.select(branch['id'], state['menu_id'], target)
    if failure == 'lost-read':
        with pytest.raises(RuntimeError, match='Read response lost'):
            c.advance(c.session)
        saved = json.loads(radio_persistence.encode(c.session))
        assert saved['replacement']['play_prefix'] == ['v1', 'v2']
        assert 'play' not in saved['replacement']
        c.session = radio_persistence.restore(saved, remote, c.session.identity, c.session.candidates)
        assert c.session.replacement.play is None
    else:
        c.advance(c.session)
    c.listening.observe(c.session)
    c.advance(c.session)
    assert cleanup and all(len(sent) == 2 for sent in cleanup), 'Playback must precede cleanup transport'
    assert all(sent[-1]['url'].endswith(f'v={target}&list=PLSESSION') for sent in cleanup)
    assert len(frames) == 2, 'Cleanup retries and checkpoint recovery must never replay the click'
    assert remote.ids[:3] == ['v1', 'v2', target]
    assert len(remote.ids) == 4 and c.status()['ahead'] == 1
    assert 'v3' not in [t['video_id'] for t in c.session.heard]
    assert c.session.replacement is None


def test_cleanup_preserves_a_song_actually_heard_during_the_handoff(poc, monkeypatch):
    import time

    c, remote, frames, *_ = poc
    c.start()
    play(c, 'v2')
    state = c.status()
    branch = state['directions'][1]
    target = branch['tracks'][2]['video_id']
    navigate = c.playback.navigate

    def handoff(*args, **kwargs):
        result = navigate(*args, **kwargs)
        # The old successor was independently observed before Music selected
        # the requested song. It belongs in history and must be retained.
        c.ctx.bridge.now_playing.update(video_id='v3')
        c.ctx.bridge.now_playing_seen_at = time.monotonic()
        c.listening.observe(c.session)
        c.ctx.bridge.now_playing.update(video_id=target)
        return result

    monkeypatch.setattr(c.playback, 'navigate', handoff)
    c.select(branch['id'], state['menu_id'], target)
    c.advance(c.session)
    assert len(frames) == 2
    assert remote.ids[:4] == ['v1', 'v2', 'v3', target]
    assert 'v3' in [t['video_id'] for t in c.session.heard]
    assert c.status()['ahead'] == 1


def test_song_click_wakes_monitor_and_starts_before_candidate_maintenance(poc, monkeypatch):
    c, remote, frames, workers, _ = poc
    c.start()
    play(c, 'v2')
    state = c.status()
    branch = state['directions'][1]
    target = branch['tracks'][2]['video_id']
    navigate = c.playback.navigate

    def handoff(*args, **kwargs):
        result = navigate(*args, **kwargs)
        c.suspend()
        return result

    def maintenance(*args):
        raise AssertionError('Candidate maintenance must not delay a requested song')

    monkeypatch.setattr(c.playback, 'navigate', handoff)
    monkeypatch.setattr(c, '_refresh_now', maintenance)
    monkeypatch.setattr(c, '_refresh_candidates', maintenance)
    monkeypatch.setattr(c.listening, 'refresh_metadata', maintenance)
    c.ctx.bridge.auto_adopt = False
    turn = next(args[0] for args, options in workers
                if options['name'].startswith('radio-session-'))
    assert turn().after == 2  # The existing iterator is waiting for its next observation.
    before = len(workers)
    assert c.select(branch['id'], state['menu_id'], target)['ok']
    assert len(workers) == before
    assert c.session.wake.is_set()
    (awakened,), options = workers[-1]
    assert options.get('delay', 0) == 0
    awakened()
    assert c.session.stop.is_set()
    assert len(frames) == 2


@pytest.mark.parametrize('arrives_during', ['observation', 'metadata'])
def test_song_arriving_during_monitor_work_preempts_the_next_maintenance_phase(poc, monkeypatch, arrives_during):
    c, remote, frames, *_ = poc
    c.start()
    play(c, 'v2')
    observe, navigate = c.listening.observe, c.playback.navigate
    chosen = []

    def choose():
        if chosen:
            return
        state = c.status()
        branch = state['directions'][1]
        target = branch['tracks'][2]['video_id']
        chosen.append(target)
        assert c.select(branch['id'], state['menu_id'], target)['ok']

    def observation(session, **kwargs):
        result = observe(session, **kwargs)
        if arrives_during == 'observation':
            choose()
        return result

    def metadata(session):
        if arrives_during == 'metadata':
            choose()
        else:
            pytest.fail('Metadata work must yield to a click received during observation')

    def candidates(session):
        pytest.fail('Candidate work must yield to the click received in this monitor pass')

    def handoff(*args, **kwargs):
        result = navigate(*args, **kwargs)
        c.suspend()
        return result

    monkeypatch.setattr(c.session.wake, 'wait', lambda timeout: None)
    monkeypatch.setattr(c, '_refresh_now', lambda session: None)
    monkeypatch.setattr(c.listening, 'observe', observation)
    monkeypatch.setattr(c.listening, 'refresh_metadata', metadata)
    monkeypatch.setattr(c, '_refresh_candidates', candidates)
    monkeypatch.setattr(c.playback, 'navigate', handoff)
    run_monitor(c, c.session)
    assert len(frames) == 2
    assert frames[-1]['url'].endswith(f'v={chosen[0]}&list=PLSESSION')


def test_lost_write_response_is_confirmed_without_duplicate_add_or_navigation(poc):
    c, remote, frames, *_ = poc
    c.start()
    play(c, 'v2')
    state = c.status()
    branch = state['directions'][1]
    target = branch['tracks'][2]['video_id']
    c.select(branch['id'], state['menu_id'], target)
    remote.lose_response = True
    remote.after_add = lambda: setattr(remote, 'fail_read', True)
    with pytest.raises(RuntimeError, match='Read response lost'):
        c.advance(c.session)
    assert target in remote.ids and len(frames) == 1
    remote.lose_response = False
    remote.after_add = lambda: None
    c.advance(c.session)
    assert len(frames) == 2
    assert remote.adds == [[target]]
    c.advance(c.session)
    assert len(frames) == 2


def test_explicit_song_can_replace_the_future_near_the_end_of_the_current_song(poc):
    c, remote, frames, *_ = poc
    c.start()
    play(c, 'v2', position=299)
    state = c.status()
    branch = state['directions'][1]
    target = branch['tracks'][2]['video_id']
    c.select(branch['id'], state['menu_id'], target)
    c.advance(c.session)
    assert remote.ids == ['v1', 'v2', target]
    assert frames[-1]['url'].endswith(f'v={target}&list=PLSESSION')


def test_lost_extension_connection_reports_playback_failure_without_repeating_it(poc):
    from yt_playlist.core.bridge import BridgeError

    c, remote, frames, *_ = poc
    c.start()
    play(c, 'v2')
    state = c.status()
    branch = state['directions'][1]
    c.select(branch['id'], state['menu_id'], branch['tracks'][2]['video_id'])
    attempts = []

    def disconnected(*args, **kwargs):
        attempts.append(args)
        raise BridgeError('Disconnected')

    c.playback.navigate = disconnected
    c.advance(c.session)
    assert c.status()['selection_error'] == 'Playback not confirmed. Check the current song before choosing again.'
    assert 'Disconnected' not in c.status()['selection_error']
    c.advance(c.session)
    assert len(attempts) == 1 and len(frames) == 1


def test_explicit_play_switches_from_paused_radio_without_creating_listening_evidence(poc):
    c, remote, frames, *_ = poc
    c.start()
    play(c, 'v2')
    state = c.status()
    branch = state['directions'][1]
    target = branch['tracks'][2]['video_id']
    heard = list(c.session.heard)
    play(c, 'v2', paused=True)
    assert c.select(branch['id'], state['menu_id'], target)['ok']
    c.advance(c.session)
    assert remote.ids == ['v1', 'v2', target]
    assert frames[-1]['url'].endswith(f'v={target}&list=PLSESSION')
    assert len(frames) == 2 and c.session.heard == heard


@pytest.mark.parametrize('value', [None, '', ' ', False, 2, [], {}])
def test_song_selection_route_validates_video_before_queue_or_playback_changes(poc, value):
    c, remote, frames, *_ = poc
    c.start()
    play(c, 'v2')
    state = c.status()
    branch = state['directions'][1]
    app = FastAPI()
    app.include_router(radio_routes.build(c.ctx))
    with TestClient(app) as client:
        result = client.post('/radio/select', json={'proposal_id': branch['id'],
            'menu_id': state['menu_id'], 'video_id': value}).json()
    assert not result['ok']
    assert c.session.requested_direction is None
    assert remote.ids == ['v1', 'v2', 'v3'] and len(frames) == 1


def test_song_selection_route_rejects_stale_and_outside_songs_then_queues_valid_choice(poc):
    c, remote, frames, *_ = poc
    assert c.bootstrap()['state']['can_play_songs'] is True
    c.start()
    play(c, 'v2')
    state = c.status()
    assert state['can_play_songs'] is True
    branch = state['directions'][1]
    target = branch['tracks'][2]['video_id']
    app = FastAPI()
    app.include_router(radio_routes.build(c.ctx))
    with TestClient(app) as client:
        for menu, video in [('expired', target), (state['menu_id'], 'outside-stream')]:
            result = client.post('/radio/select', json={'proposal_id': branch['id'],
                'menu_id': menu, 'video_id': video}).json()
            assert not result['ok'] and result['stale']
            assert c.session.requested_direction is None
        result = client.post('/radio/select', json={'proposal_id': branch['id'],
            'menu_id': state['menu_id'], 'video_id': target}).json()
        assert result['ok'] and result['updating']
    assert remote.ids == ['v1', 'v2', 'v3'] and len(frames) == 1
    c.advance(c.session)
    assert frames[-1]['url'].endswith(f'v={target}&list=PLSESSION')
