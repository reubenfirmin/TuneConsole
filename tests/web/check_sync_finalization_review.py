"""Independent sync admission, partial progress, and reader/publication checks."""
import json
from threading import Event, get_ident
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient, _track
from yt_playlist.controllers import library_synchronization
from yt_playlist.web.app import create_app


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    # Keep the actual callback; this module explicitly registers its sync turn.
    pass


@pytest.mark.parametrize('entry_point', ['manual-http', 'scheduled'])
def test_sync_publishes_later_work_and_retries_missing_playlist_with_reader_acquisition(
        file_backed_store, monkeypatch, record_property, entry_point):
    store = file_backed_store
    account = store.accounts.upsert_account('Review', None, True)
    now, connected = [200.], [False]
    acquired, publications = [], []
    current = [None]
    playlist_tracks = {
        'early': [{**_track('early-source', 'Early Song', 'Review Artist'), 'likeStatus': 'LIKE'}],
        'later': [{**_track('later-source', 'Later Song', 'Review Artist'), 'likeStatus': 'LIKE'}],
    }

    def phase(operation):
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                current[0].coordinator.current, get_ident())

    class Client(FakeClient):
        def get_library_playlists(self, limit=None):
            acquired.append(phase('playlist-listing'))
            return super().get_library_playlists(limit)

        def get_playlist(self, playlistId, limit=None):
            acquired.append(phase('playlist:' + playlistId))
            if playlistId == 'early' and not connected[0]:
                raise TimeoutError('Controlled early-playlist outage')
            return super().get_playlist(playlistId, limit)

        def get_library_songs(self, limit=None):
            acquired.append(phase('saved-songs'))
            return [_track('saved-source', 'Saved Song', 'Review Artist')]

        def get_history(self):
            acquired.append(phase('history'))
            return [{**_track('history-source', 'Heard Song', 'Review Artist'), 'played': 'Today'}]

        def get_library_albums(self, limit=None):
            acquired.append(phase('saved-albums'))
            return [{'browseId': 'review-album', 'title': 'Review Album',
                     'artists': [{'name': 'Review Artist'}]}]

        def get_album(self, browseId):
            acquired.append(phase('album:' + browseId))
            return {'title': 'Review Album', 'artists': [{'name': 'Review Artist'}],
                    'tracks': [_track('album-source', 'Album Song', 'Review Artist')],
                    'trackCount': 1}

    provider = Client(playlists=[{'playlistId': pid, 'title': pid.title(), 'count': 1}
                                for pid in ('early', 'later')], tracks=playlist_tracks)
    monkeypatch.setattr(library_synchronization, 'with_retry', lambda fn, **_kwargs: fn())
    app = create_app(store, lambda: {account: provider}, now_fn=lambda: now[0], background_work=False)
    ctx = app.state.ctx
    ctx.bridge = SimpleNamespace(connected=True, connection_id=1)
    current[0] = ctx.work
    completed = Event()
    original_finish = ctx.jobs._finish

    def finished(job):
        original_finish(job)
        if job.kind == 'library':
            completed.set()

    monkeypatch.setattr(ctx.jobs, '_finish', finished)
    for repository, method in ((store.sync.repository, 'begin_attempt'),
                               (store.sync.repository, 'finish_attempt'),
                               (store.playlists.repository, 'publish_playlist_snapshot'),
                               (store.collection.repository, 'store_snapshot_observation')):
        original = getattr(repository, method)

        def publish(*args, _original=original, _method=method, **kwargs):
            publications.append(phase(_method))
            return _original(*args, **kwargs)

        monkeypatch.setattr(repository, method, publish)

    with TestClient(app, base_url='http://localhost') as client:
        def run():
            completed.clear()
            if entry_point == 'manual-http':
                response = client.post('/sync')
                assert response.status_code == 200, response.text
                job_id = response.json()['job_id']
            else:
                ctx.background_jobs.register('library sync', ctx.background_jobs._sync, 30)
                assert completed.wait(10), 'The registered sync turn did not complete'
                job_id = ctx.jobs.latest('library', None).id
            response = client.get(f'/sync/events/{job_id}')
            assert response.status_code == 200, response.text
            events = [json.loads(line[6:]) for line in response.text.splitlines()
                      if line.startswith('data: ')]
            assert events[-1]['type'] == 'end'
            assert ctx.work.wait(10)
            return ctx.jobs.get(job_id), events

        first, first_events = run()
        record_property('initial_outcome', first.result)
        record_property('initial_provider_phases', list(acquired))
        assert first.done and first.outcome == 'partial', first.result
        resources = first.result['accounts'][str(account)]['resources']
        assert resources['playlists']['items']['early']['status'] == 'failed'
        assert resources['playlists']['items']['later']['status'] == 'complete'
        assert resources['history']['status'] == resources['saved_songs']['status'] == 'complete'
        assert first.result['resources']['album_tracks']['status'] == 'complete'
        playlists = {row.provider_playlist_id: row for row in store.playlists.get_playlists()}
        assert set(playlists) == {'later'}
        later_ids = store.playlists.get_playlist_track_ids(playlists['later'].id)
        assert later_ids and store.tracks.track_detail('later-source')['title'] == 'Later Song'
        assert store.tracks.track_detail('saved-source')['title'] == 'Saved Song'
        assert store.tracks.track_detail('album-source')['title'] == 'Album Song'
        assert store.history.recent_plays_with_ts()
        assert store.settings.get_setting('last_sync_at') is None
        earlier_calls = list(acquired)
        now[0], connected[0], ctx.bridge.connection_id = 500., True, 2
        final, final_events = run()
        record_property('final_outcome', final.result)
        record_property('provider_phases', acquired)
        record_property('publication_phases', publications)
        assert final.done and final.outcome == ('partial' if entry_point == 'scheduled' else 'complete'), final.result
        assert final.result['accounts'][str(account)]['resources']['playlists']['status'] == 'complete'
        playlists = {row.provider_playlist_id: row for row in store.playlists.get_playlists()}
        assert set(playlists) == {'early', 'later'}
        assert store.playlists.get_playlist_track_ids(playlists['later'].id) == later_ids
        assert store.tracks.track_detail('early-source')['title'] == 'Early Song'
        assert [row[0] for row in acquired].count('playlist:later') == (1 if entry_point == 'scheduled' else 2)
        assert [row[0] for row in acquired].count('playlist:early') == 2
        assert len(acquired) > len(earlier_calls)
        if entry_point == 'scheduled':
            # Reusing healthy membership does not claim a complete new neutral-
            # rating snapshot. The ordinary full-refresh deadline clears that.
            assert final.result['accounts'][str(account)]['resources']['ratings']['status'] == 'partial'
            assert store.settings.get_setting('last_sync_at') is None
            now[0] = 200. + 86400
            final, final_events = run()
            assert final.done and final.outcome == 'complete', final.result
            record_property('full_refresh_outcome', final.result)
        assert float(store.settings.get_setting('last_sync_at')) == now[0]
        assert all(row[1:3] == (1, True) for row in acquired)
        assert publications and all(row[1:3] == (0, True) for row in publications)
        assert len({row[-1] for row in publications}) == 1
        assert {row[-1] for row in acquired}.isdisjoint(row[-1] for row in publications)
        record_property('entry_point', entry_point)
        record_property('initial_event_outcome', first_events[-1]['outcome'])
        record_property('final_event_outcome', final_events[-1]['outcome'])
        record_property('retained_later_playlist_entry_ids', later_ids)
        record_property('final_playlist_ids', {key: row.id for key, row in playlists.items()})
