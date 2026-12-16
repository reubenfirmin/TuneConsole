"""On Air saves recording occurrences before its independent YouTube projection.

The shared playlist mirror owns provider substitution, uncertain writes and
external-edit reconciliation (test_playlist_mirroring.py). On Air must retain
its saved queue and musical choices through those transport outcomes; it does
not wait for or interpret an extension completion response.
"""
from copy import deepcopy

import pytest

from tests.radio_session_support import poc, play, wait_for_preparation
from tests.test_playlist_mirroring import SubstitutingMirror


def saved(radio):
    return radio.ctx.store.playlists.device_playlist(radio.session.local_id)


def synchronize(radio):
    return radio.work.start_worker(lambda: radio.playback.sync(radio._delivery(radio.session)),
                                   worker='radio_session').result(10)


@pytest.mark.parametrize('lost_acknowledgement', [False, True])
def test_rotation_saves_one_occurrence_and_never_replays_a_lost_provider_append(
        poc, lost_acknowledgement):
    radio, remote, frames, _, songs = poc
    assert radio.start(songs[0]['video_id'])['ok']
    wait_for_preparation(radio)
    before = deepcopy(saved(radio)['entries'])
    remote.fail_after_add = lost_acknowledgement
    play(radio, songs[1]['video_id'])
    after = saved(radio)
    assert after['entries'][:3] == before and len(after['entries']) == 4
    assert [row['identity_key'] for row in after['entries']] == [
        track['key'] for track in radio.session.tracks]
    writes, commands = remote.writes, list(frames)
    # Presenting the same app occurrence again is not a second song change.
    play(radio, songs[1]['video_id'])
    synchronize(radio)
    assert saved(radio) == after and remote.writes == writes and frames == commands
    assert remote.creations == 1
    assert [track['videoId'] for track in remote.playlists['PL_MIRROR_1']['tracks']] == [
        track['video_id'] for track in radio.session.tracks]
    assert radio.session.directions.feedback == {}
    assert radio.ctx.bridge.now_playing is None


def test_failed_provider_read_preserves_saved_append_and_dispatches_desired_queue(poc, monkeypatch):
    radio, remote, frames, _, songs = poc
    assert radio.start(songs[0]['video_id'])['ok']
    wait_for_preparation(radio)
    before = deepcopy(saved(radio)['entries'])
    get_playlist = remote.get_playlist

    def unavailable(*args, **kwargs):
        raise OSError('Temporary provider read failure')

    monkeypatch.setattr(remote, 'get_playlist', unavailable)
    play(radio, songs[1]['video_id'])
    committed = saved(radio)
    assert committed['entries'][:3] == before and len(committed['entries']) == 4
    assert radio.status()['active']
    assert any(frame.get('type') == 'radio-session' and len(frame['videoIds']) == 4
               for frame in frames)
    assert radio.session.directions.feedback == {}

    monkeypatch.setattr(remote, 'get_playlist', get_playlist)
    synchronize(radio)
    assert saved(radio) == committed
    assert [track['videoId'] for track in remote.playlists['PL_MIRROR_1']['tracks']] == [
        track['video_id'] for track in radio.session.tracks]
    assert radio.ctx.bridge.now_playing is None


def test_provider_substitution_does_not_change_the_saved_recording_or_app_occurrence(poc, monkeypatch):
    radio, remote, _, _, songs = poc
    assert radio.start(songs[0]['video_id'])['ok']
    wait_for_preparation(radio)
    play(radio, songs[1]['video_id'])
    original = deepcopy(saved(radio))
    tracks = deepcopy(radio.session.tracks)
    get_playlist = remote.get_playlist

    def substitute(identity, limit=None):
        return SubstitutingMirror.read_detail(identity, get_playlist(identity, limit=limit))

    monkeypatch.setattr(remote, 'get_playlist', substitute)
    synchronize(radio)
    assert saved(radio) == original
    assert radio.session.tracks == tracks
    assert radio.status()['active'] and radio.session.directions.feedback == {}
    assert radio.ctx.bridge.now_playing is None


def test_external_provider_edit_cannot_replace_the_app_queue_or_become_a_taste_signal(poc):
    radio, remote, frames, _, songs = poc
    assert radio.start(songs[0]['video_id'])['ok']
    wait_for_preparation(radio)
    before = deepcopy(saved(radio)['entries'])
    remote.playlists['PL_MIRROR_1']['tracks'].append(remote._track('external-only'))
    play(radio, songs[1]['video_id'])
    committed = saved(radio)
    assert committed['entries'][:3] == before and len(committed['entries']) == 4
    assert [row['identity_key'] for row in committed['entries']] == [
        track['key'] for track in radio.session.tracks]
    assert all(track['video_id'] != 'external-only' for track in radio.session.tracks)
    assert radio.status()['active'] and not radio.session.stop.is_set()
    assert radio.session.directions.feedback == {}
    assert any(frame.get('type') == 'radio-session' and len(frame['videoIds']) == 4
               for frame in frames)
    synchronize(radio)
    assert saved(radio) == committed
    assert remote.creations == 1 and radio.ctx.bridge.now_playing is None
