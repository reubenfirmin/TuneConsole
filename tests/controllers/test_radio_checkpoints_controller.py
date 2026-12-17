"""Radio checkpoint orchestration uses mocked SQL, catalog and file owners."""
from contextlib import nullcontext
import json
from unittest.mock import Mock, create_autospec

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.controllers.radio_checkpoints import RadioCheckpoints
from yt_playlist.core import radio_checkpoint_policy
from yt_playlist.core.collection_files import RecoveryFiles
from yt_playlist.repos.radio_checkpoints import RadioCheckpointRepo
from yt_playlist.controllers.tracks import Tracks

pytestmark = pytest.mark.usefixtures('no_database')


@pytest.fixture
def checkpoints():
    repo = create_autospec(RadioCheckpointRepo, instance=True, spec_set=True)
    tracks = create_autospec(Tracks, instance=True, spec_set=True)
    files = create_autospec(RecoveryFiles, instance=True, spec_set=True)
    files.retained.side_effect = nullcontext
    repo.save_facts.return_value = {'head': None, 'existing': None}
    repo.publish.return_value = ('episode', 1)
    repo.reserve_file.return_value = 41
    files.describe.return_value = ('digest', 100)
    files.publish_reserved.return_value = ('checkpoint', 'digest', 100)
    return RadioCheckpoints(repo, tracks, files, nullcontext)


def state(**values):
    return {'version': 2, 'phase': 'playing', 'episode_id': 'episode', 'identity': None,
            'playlist': None, 'app_owned': True, 'local_id': 12, 'tracks': [], **values}


def reference(**values):
    return {'id': 'episode', 'revision': 1, 'account_id': None, 'status': 'playing',
            'local_playlist_id': 12,
            'recovery_filename': 'checkpoint', 'recovery_digest': 'digest', 'recovery_bytes': 100,
            'operation_json': None, **values}


def test_file_record_commits_before_file_and_radio_selection(checkpoints):
    owner = checkpoints
    order = Mock()
    order.attach_mock(owner.repository.reserve_file, 'reserve')
    order.attach_mock(owner.files.publish_reserved, 'file')
    order.attach_mock(owner.repository.publish, 'sql')
    value = state(tracks=[{'key': 'song|artist', 'recording_id': 7, 'video_id': 'video'}], position=0)
    assert owner.save(json.dumps(value), expected=None) == ('episode', 1)
    assert [call[0] for call in order.mock_calls] == ['reserve', 'file', 'sql']
    owner.repository.reserve_file.assert_called_once_with('episode', ('digest', 100))
    owner.files.publish_reserved.assert_called_once_with(41, 'radio-session', 'episode', value,
                                                       expected=('digest', 100))
    assert owner.repository.publish.call_args.kwargs['file_id'] == 41
    owner.tracks.observe_track_entry.assert_not_called()
    assert owner.repository.publish.call_args.args[4] == [(0, 7, None, None, 'current')]


def test_app_queue_keeps_recording_ids_when_metadata_keys_change(checkpoints):
    value = state(tracks=[{'key': 'old title|artist', 'recording_id': 7},
                          {'key': 'old title|artist', 'recording_id': 7}], position=1)
    checkpoints.save(json.dumps(value), expected=None)
    assert checkpoints.repository.publish.call_args.args[4] == [
        (0, 7, None, None, 'pending'), (1, 7, None, None, 'current')]
    checkpoints.tracks.observe_track_entry.assert_not_called()


def test_failed_file_does_not_select_checkpoint(checkpoints):
    checkpoints.files.publish_reserved.side_effect = OSError('full')
    with pytest.raises(OSError):
        checkpoints.save(json.dumps(state(tracks=[{'recording_id': 7}])), expected=None)
    checkpoints.tracks.observe_track_entry.assert_not_called()
    checkpoints.repository.publish.assert_not_called()


def test_stale_checkpoint_does_not_publish_files(checkpoints):
    checkpoints.repository.save_facts.return_value['head'] = reference(revision=2)
    with pytest.raises(ValueError, match='changed.*worker'):
        checkpoints.save(json.dumps(state(tracks=[{'recording_id': 7}])), expected=('episode', 1))
    checkpoints.tracks.observe_track_entry.assert_not_called()
    checkpoints.files.publish_reserved.assert_not_called()
    checkpoints.repository.reserve_file.assert_not_called()


@pytest.mark.parametrize('change', [
    {'identity': '3'}, {'identity': 3}, {'app_owned': False}, {'local_id': None},
    {'episode_id': ''}, {'episode_id': []},
])
def test_invalid_owner_does_not_publish_checkpoint(checkpoints, change):
    with pytest.raises(ValueError, match='Radio checkpoint requires'):
        checkpoints.save(json.dumps(state(**change)), expected=None)
    checkpoints.files.publish_reserved.assert_not_called()
    checkpoints.repository.reserve_file.assert_not_called()
    checkpoints.repository.publish.assert_not_called()


def test_load_projects_saved_local_playlist_id_from_header(checkpoints):
    checkpoints.repository.checkpoint_facts.return_value = {'header': reference(local_playlist_id=12), 'queue': [
        {'position': 0, 'recording_id': 7, 'video_id': None, 'identity_key': 'new-key', 'state': 'current'}]}
    checkpoints.files.read.return_value = state(local_id=None, tracks=[{'recording_id': 7, 'key': 'old-key'}],
                                                position=0)
    value, revision = checkpoints.load()
    assert revision == ('episode', 1)
    assert value['local_id'] == 12
    checkpoints.files.read.assert_called_once_with(('checkpoint', 'digest', 100), kind='radio-session', owner='episode')
    checkpoints.repository.checkpoint_facts.assert_called_once_with()


def test_origins_are_written_and_read_through_the_repository(checkpoints):
    checkpoints.repository.playlist_ids.return_value = ['one', 'two']
    checkpoints.remember_playlists(iter(['one', 'two']), account=3)
    checkpoints.repository.remember_playlists.assert_called_once_with(['one', 'two'], 3)
    assert checkpoints.playlist_ids() == ['one', 'two']
    checkpoints.repository.playlist_ids.assert_called_once_with()


def test_invalid_origin_does_not_write_partial_batch(checkpoints):
    with pytest.raises(ValueError, match='provider playlist ID'):
        checkpoints.remember_playlists(['one', ''])
    checkpoints.repository.remember_playlists.assert_not_called()
