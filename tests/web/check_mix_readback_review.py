"""Independent review: delayed readback must not replay an acknowledged mix save."""

import json
from pathlib import Path

import pytest

from tests.conftest import FakeClient
from tests.playlist_fixture_support import remote_catalog
from tests.test_generated_playlists import _client, _mirror_on_worker


@pytest.mark.parametrize('include_handles', [False, True], ids=['missing-handles', 'normal-handles'])
def test_delayed_readback_preserves_one_remote_copy(store, monkeypatch, pytestconfig, include_handles):
    class LaggingReadback(FakeClient):
        visible = False

        def add_playlist_items(self, playlistId, videoIds, *, duplicates=False):
            before = len(self._tracks.get(playlistId, []))
            result = super().add_playlist_items(playlistId, videoIds, duplicates=duplicates)
            if include_handles:
                self._tracks[playlistId] = [
                    {**row, 'setVideoId': row.get('setVideoId') or f'review-handle-{index}'}
                    for index, row in enumerate(self._tracks[playlistId])
                ]
                result['playlistEditResults'] = [
                    {'videoId': row['videoId'], 'setVideoId': row['setVideoId']}
                    for row in self._tracks[playlistId][before:]
                ]
            return result

        def get_playlist(self, playlistId, limit=100):
            detail = super().get_playlist(playlistId, limit)
            if self.added and not self.visible:
                return {**detail, 'tracks': [], 'trackCount': 0}
            return detail

    account = store.accounts.upsert_account('review', None, True)
    provider = LaggingReadback()
    tracks = [{'video_id': 'review-one', 'title': 'First song', 'artist': 'Artist'},
              {'video_id': 'review-two', 'title': 'Second song', 'artist': 'Artist'}]
    provider._catalog.update(remote_catalog(tracks))
    client = _client(store, lambda: {account: provider})
    observations = {}

    def observe(label, response):
        assert response.status_code == 200
        saved, = store.playlists.get_playlists()
        state = store.playlists.repository.mirror_state(saved.id)
        observations[label] = {
            'response': response.json(),
            'local_order': [row['video_id'] for row in store.charts.playlist_tracks_detail(saved.id)],
            'provider_order': [row['videoId'] for row in provider._tracks.get(saved.provider_playlist_id, [])],
            'provider_adds': list(provider.added),
            'provider_removals': list(provider.removed),
            'mirror_attempt': json.loads(state['mirror_attempt']) if state['mirror_attempt'] else None,
            'playback_plan': store.playlists.playback_plan(saved.id),
        }

    with client:
        observe('saved', client.post('/home/generate', data={
            'name': 'Readback review', 'tracks': json.dumps(tracks), 'mix_card': '1',
            'launch_id': 'review-delayed-readback',
        }, headers={'HX-Request': 'true'}))
        saved, = store.playlists.get_playlists()
        client.app.state.ctx.work.start_worker(
            store.playlists.reconcile_mirror, args=(saved.id, {account: provider})).result(10)
        observe('readback_still_missing', client.post('/home/generate/reconcile', data={
            'launch_id': 'review-delayed-readback',
        }))
        provider.visible = True
        _mirror_on_worker(client, store, saved.id, {account: provider})
        observe('readback_available', client.post('/home/generate/reconcile', data={
            'launch_id': 'review-delayed-readback',
        }))
    report = Path(pytestconfig.getoption('output')) / f'mix-readback-observations-{include_handles}.json'
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(observations, indent=2))

    expected = ['review-one', 'review-two']
    assert all(stage['local_order'] == expected for stage in observations.values())
    assert len(observations['saved']['provider_adds']) == 0
    assert len(observations['readback_still_missing']['provider_adds']) == 1, observations
    assert observations['readback_available']['provider_order'] == expected, observations
    assert [entry['videoId'] for entry in observations['saved']['response']['entries']] == expected
    assert observations['readback_available']['response'] == observations['saved']['response']
