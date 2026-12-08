"""Playlist policy and ingestion ordering use mocked repository boundaries."""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.controllers.playlists import Playlists
from yt_playlist.controllers.radio_checkpoints import RadioCheckpoints
from yt_playlist.library.playlist_metadata import GENERATED_DESCRIPTION, PROMOTED_DESCRIPTION, content_hash
from yt_playlist.repos.playlists import PlaylistRepo
from yt_playlist.controllers.tracks import Tracks

pytestmark = pytest.mark.usefixtures('no_database')


@pytest.fixture
def playlists():
    repo = create_autospec(PlaylistRepo, instance=True, spec_set=True)
    tracks = create_autospec(Tracks, instance=True, spec_set=True)
    radio = create_autospec(RadioCheckpoints, instance=True, spec_set=True)
    return Playlists(repo, tracks, radio, nullcontext)


@pytest.mark.parametrize('types,kind', [([], ''), ([None], 'mix'),
    (['MUSIC_VIDEO_TYPE_ATV', None], 'audio'), (['MUSIC_VIDEO_TYPE_OMV', 'OTHER'], 'video'),
    (['MUSIC_VIDEO_TYPE_ATV', 'MUSIC_VIDEO_TYPE_OMV'], 'mixed')])
def test_media_classification_is_product_policy(playlists, types, kind):
    playlists.repository.playlist_video_types.return_value = types
    assert playlists.playlist_kind(4) == kind


def test_generated_description_and_explicit_adoption_are_supplied_to_sql(playlists):
    playlists.mark_generated_playlist('scope')
    playlists.repository.set_playlist_provenance.assert_called_once_with(
        'scope', origin='tuneconsole', adopted=False, description=GENERATED_DESCRIPTION)
    playlists.adopt_generated_playlist('scope')
    playlists.repository.adopt_generated_playlist.assert_called_once_with('scope', PROMOTED_DESCRIPTION)


@pytest.mark.parametrize('description', [None, GENERATED_DESCRIPTION, 'Ordinary remote description'])
def test_stale_or_missing_remote_marker_cannot_reverse_explicit_adoption(playlists, description):
    playlists.repository.playlist_reference.return_value = 12
    playlists.repository.playlist_provenance.return_value = {
        'origin': 'tuneconsole', 'adopted': 1, 'description': PROMOTED_DESCRIPTION}
    playlists.reconcile_playlist_provenance('remote', description, account_id=3)
    playlists.repository.set_playlist_provenance.assert_called_once_with(12, origin='tuneconsole', adopted=1,
        description=description if description is not None else PROMOTED_DESCRIPTION)


def test_ordinary_playlist_does_not_acquire_generated_provenance(playlists):
    playlists.repository.playlist_provenance.return_value = {'origin': 'ordinary', 'adopted': 1, 'description': None}
    playlists.reconcile_playlist_provenance('remote', 'My playlist')
    playlists.repository.set_playlist_provenance.assert_not_called()


def test_cleanup_classifies_provider_types_and_retains_unique_recording_keys(playlists):
    playlists.repository.cleanup_membership_facts.return_value = {
        'playlists': [SimpleNamespace(id=4, playlist_scope_id=12), SimpleNamespace(id=5, playlist_scope_id=13)],
        'keys': {4: {'one'}, 5: {'two'}}, 'types': {4: {'MUSIC_VIDEO_TYPE_OMV', 'OTHER'}, 5: set()}, 'excluded': {4}}
    result = playlists.cleanup_memberships()
    assert result.kinds == {12: 'video', 13: 'mix'}
    assert result.keys == {4: frozenset({'one'}), 5: frozenset({'two'})}
    assert result.excluded == {4}


def test_snapshot_preserves_occurrences_while_hashing_distinct_recordings(playlists):
    playlists.repository.playlist_revision.return_value = 7
    playlists.repository.snapshot_track_facts.return_value = [
        {'id': 8, 'identity_key': 'same'}, {'id': 8, 'identity_key': 'same'}, {'id': 9, 'identity_key': 'same'}]
    playlists.publish_playlist_snapshot(3, 'remote', 'Title', [8, 8, 9], 10, expected_revision=7)
    playlists.repository.publish_playlist_snapshot.assert_called_once_with(3, 'remote', 'Title', [8, 8, 9], 10,
        expected_revision=7, digest=content_hash(['same', 'same']), thumbnail=None, created_at=None,
        remote_items=None)


def test_stale_snapshot_does_not_resolve_or_publish_membership(playlists):
    playlists.repository.playlist_revision.return_value = 8
    assert playlists.publish_playlist_snapshot(3, 'remote', 'Old', [1], 10, expected_revision=7) is None
    playlists.repository.snapshot_track_facts.assert_not_called()
    playlists.repository.publish_playlist_snapshot.assert_not_called()


def test_song_like_projects_only_into_existing_liked_music_membership(playlists):
    playlists.repository.liked_membership_playlist.return_value = None
    playlists.set_song_liked(3, 'video', True)
    playlists.repository.set_liked_memberships.assert_not_called()
    playlists.repository.liked_membership_playlist.return_value = 4
    playlists.set_song_liked(3, 'video', True)
    playlists.repository.liked_membership_playlist.assert_called_with(3, 'LM')
    playlists.repository.set_liked_memberships.assert_called_once_with(4, {'video': True}, require_library=True)
