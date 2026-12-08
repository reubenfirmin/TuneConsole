"""Saved playlist publication, launch identity and concurrent checkpoint ownership."""
from copy import deepcopy
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from tests.radio_session_support import (
    uncontended_poc as poc, completed_radio_schema, completed_radio_store, play,
    wait_for_preparation,
)
from yt_playlist.web.radio_persistence import RadioPersistence


def test_checkpoint_read_cannot_rewind_a_concurrent_save_revision():
    saved = {'state': {'version': 2, 'phase': 'playing', 'episode_id': 'episode'},
             'revision': ('episode', 1)}
    reading, release, written = threading.Event(), threading.Event(), threading.Event()
    hold_read = False

    def load():
        state, revision = dict(saved['state']), saved['revision']
        if hold_read:
            reading.set()
            assert release.wait(3), 'The test did not release the checkpoint read'
        return state, revision

    def save(encoded, *, expected):
        assert expected == saved['revision'], 'An older read rewound the write revision'
        saved.update(state=json.loads(encoded), revision=('episode', expected[1] + 1))
        written.set()
        return saved['revision']

    persistence = RadioPersistence(SimpleNamespace(load=load, save=save),
                                   snapshot=lambda session: json.dumps(session.state))

    def save_position(position):
        persistence.save(SimpleNamespace(initial_publication=None,
            state={**saved['state'], 'position': position}))

    hold_read = True
    with ThreadPoolExecutor(max_workers=2) as workers:
        read = workers.submit(persistence.load)
        try:
            assert reading.wait(2)
            write = workers.submit(save_position, 1)
            assert written.wait(1), 'A waiting read must not hold checkpoint write ownership'
        finally:
            release.set()
        assert read.result(timeout=3)['position'] == 1
        write.result(timeout=3)
    assert persistence.revision == saved['revision']
    save_position(2)
    assert saved['state']['position'] == 2


def test_existing_queue_retains_transient_progress_during_read_only_repair(poc):
    controller, remote, frames, *_ = poc
    assert controller.start()['ok']
    wait_for_preparation(controller)
    store, session = controller.ctx.store, controller.session
    committed = store.radio_checkpoints.load()
    saved = store.playlists.device_playlist(session.local_id)
    first = controller.recordings.entries(session)[0]
    before = deepcopy((remote.playlists, remote.creations, remote.writes, frames))
    store.activity_paused = True
    store.conn.execute('PRAGMA query_only=ON')
    try:
        # This existing slot needs no new playlist write. Its app progress can
        # stay useful in memory while database repair deliberately drops saves.
        assert controller.rotate_recording(session.episode_id, first['occurrenceId'])['ok']
        wait_for_preparation(controller)
        assert controller.persistence.load()['position'] == 0
        assert store.radio_checkpoints.load() == committed
        assert store.playlists.device_playlist(session.local_id) == saved
    finally:
        store.conn.execute('PRAGMA query_only=OFF')
        store.activity_paused = False
    controller._persist(session)
    assert store.radio_checkpoints.load()[0]['position'] == 0
    assert controller.persistence.transient is None
    assert (remote.playlists, remote.creations, remote.writes, frames) == before


def test_launch_saves_no_provider_or_browser_side_effect_before_ordinary_queue(poc, monkeypatch):
    from yt_playlist.web import radio_recording_playback

    controller, remote, frames, *_ = poc
    initial = controller.ctx.store.radio_checkpoints.load()

    def failed_save(*args, **kwargs):
        raise OSError('local playlist save failed')

    monkeypatch.setattr(radio_recording_playback, 'save_generated', failed_save)
    with pytest.raises(OSError, match='local playlist save failed'):
        controller.start(seed_video_id='v1')
    assert controller.session is None
    assert controller.ctx.store.radio_checkpoints.load() == initial
    assert not remote.creations and not remote.writes and not frames


@pytest.mark.parametrize('failure', ['disconnected', 'lost_create_reply'])
def test_saved_queue_and_preparation_survive_provider_failure(poc, monkeypatch, failure):
    controller, remote, _, *_ = poc
    if failure == 'disconnected':
        def unavailable(*args, **kwargs):
            raise OSError('provider unavailable')
        monkeypatch.setattr(remote, 'create_playlist', unavailable)
    else:
        remote.fail_after_create = True
    result = controller.start(seed_video_id='v1')
    assert result['ok'] and result['entries'][0]['videoId'] == 'v1'
    wait_for_preparation(controller)
    session = controller.session
    saved = controller.ctx.store.playlists.device_playlist(session.local_id)
    assert len(saved['entries']) == len(session.tracks) == 3
    assert len(controller.status()['directions']) == 4
    assert all(branch['tracks'] for branch in controller.status()['directions'])
    assert controller.ctx.bridge.now_playing is None
    assert controller.persistence.load()['local_id'] == session.local_id
    assert controller.ctx.store.playlists.mirror_state(session.local_id) is not None


def test_repeated_launch_id_reads_one_saved_queue_without_replaying_dispatch(poc):
    controller, remote, frames, *_ = poc
    with controller.launch_request('one-launch') as launch:
        first = controller.start(seed_video_id='v1', launch=launch)
    assert first['ok']
    wait_for_preparation(controller)
    session = controller.session
    expected = controller.recordings.entries(session)
    before = deepcopy((remote.playlists, remote.creations, remote.writes, frames))
    with controller.launch_request('one-launch') as launch:
        replay = controller.start(seed_video_id='v20', launch=launch)
    assert replay['ok'] and replay['joined']
    assert replay['episode_id'] == first['episode_id']
    assert replay['local_id'] == first['local_id']
    assert replay['entries'] == expected
    assert controller.session is session
    assert (remote.playlists, remote.creations, remote.writes, frames) == before


def test_seed_choice_is_saved_once_without_manufacturing_a_listen(poc):
    from yt_playlist.composition.playback_feedback import drain
    from yt_playlist.rec import choice_evidence

    controller, _, _, _, pool = poc
    store = controller.ctx.store
    video = pool[0]['video_id']
    menu = choice_evidence.issue(store, 'radio', [{'id': video, 'tracks': [pool[0]]}], 1200, context={})
    assert choice_evidence.respond(store, menu, 'visible', 1201, visible=[video])
    controller.offer_id, controller.offer = menu, [pool[0]]
    with controller.launch_request('selected-seed') as launch:
        assert controller.start(seed_video_id=video, menu_id=menu, launch=launch)['ok']
    wait_for_preparation(controller)

    def responses():
        controller.work.command(drain, store, limit=128)
        return [(row['kind'], row.get('option_id'), row['at'])
                for row in store.rec_ledger.evidence().records('response')
                if row['opportunity_id'] == menu and row['kind'] != 'experience']

    expected = [('visible', None, 1201), ('choice', video, 1234)]
    assert responses() == expected
    assert controller.ctx.bridge.now_playing is None and controller.session.heard == []
    with controller.launch_request('selected-seed') as launch:
        assert controller.start(seed_video_id=video, menu_id=menu, launch=launch)['ok']
    play(controller, video)
    # The generic app slot is a queue timeline event. Listening capture owns
    # actual starts; neither queue rotation nor launch replay invents one.
    assert responses() == expected


def test_playlist_seed_preserves_order_repeats_and_a_local_source(poc, tmp_path):
    from tests.test_playlist_mirroring import _local, _video

    controller, *_ = poc
    store = controller.ctx.store
    local = _local(store, tmp_path)
    video = _video(store, 'v2')
    original = store.playlists.create_device_playlist('Seed queue', [
        video, (*local, None, local[0]), _video(store, 'v1'), video],
        account_id=store.accounts.get_master_account().id)
    source = store.playlists.device_playlist(original)
    result = controller.start(playlist_id=original)
    assert result['ok']
    wait_for_preparation(controller)
    saved = store.playlists.device_playlist(result['local_id'])
    assert result['local_id'] != original
    assert [row['recording_id'] for row in saved['entries']] == [row['recording_id'] for row in source['entries']]
    assert [row['identity_key'] for row in saved['entries']] == [row['identity_key'] for row in source['entries']]
    assert saved['entries'][1]['source_pin_id'] == local[0]
    assert [entry['source'] for entry in result['entries']] == ['youtube', 'local', 'youtube', 'youtube']
    assert result['entries'][1]['localId'] == 'local-only'
    assert result['entries'][0]['occurrenceId'] != result['entries'][3]['occurrenceId']
    assert store.playlists.device_playlist(original) == source


def test_superseded_episode_cannot_rotate_resume_serve_or_save_over_new_owner(poc):
    controller, remote, frames, *_ = poc
    assert controller.start(seed_video_id='v1')['ok']
    play(controller, 'v1')
    old = controller.session
    occurrence = controller.recordings.entries(old)[0]['occurrenceId']
    assert controller.start(seed_video_id='v20')['ok']
    wait_for_preparation(controller)
    current = controller.session
    saved = controller.persistence.load()
    before = deepcopy((controller.ctx.store.playlists.device_playlist(current.local_id),
                       remote.playlists, remote.creations, remote.writes, frames))
    assert controller.rotate_recording(old.episode_id, occurrence) == {'ok': False}
    assert controller.recording_resume(old.local_id, old.episode_id, 0) == {'ok': False}
    assert controller.recording_transition(old.episode_id, occurrence, advance=True) == {'ok': False, 'entries': []}
    controller._persist(old)
    assert controller.persistence.load() == saved
    assert (controller.ctx.store.playlists.device_playlist(current.local_id),
            remote.playlists, remote.creations, remote.writes, frames) == before
