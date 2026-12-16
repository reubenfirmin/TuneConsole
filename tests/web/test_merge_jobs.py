"""Draft-job receipts expose completion without replaying an edit."""
import json

from fastapi.testclient import TestClient

from tests.web_support import complete_merge_update
from yt_playlist.controllers.merge_drafts import MergeDrafts
from yt_playlist.web.app import create_app


def test_failed_draft_job_terminates_and_a_later_edit_can_complete(file_backed_store, monkeypatch):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    first = store.playlists.upsert_playlist(account, 'a', 'First', 1, 'h', 1.)
    second = store.playlists.upsert_playlist(account, 'b', 'Second', 1, 'h', 1.)
    track = store.tracks.upsert_track('one', 'One', 'Artist', None, 180)
    store.playlists.set_playlist_tracks(first, [track])
    store.playlists.set_playlist_tracks(second, [track])
    ids = f'{first},{second}'
    app = create_app(store, dict, background_work=False)
    ctx = app.state.ctx
    calls = []

    def fail(*args):
        calls.append(1)
        raise ValueError('Private database diagnostic')

    with TestClient(app, base_url='http://localhost') as client:
        assert client.get('/merge', params={'ids': ids}).status_code == 200
        with monkeypatch.context() as failing:
            failing.setattr(MergeDrafts, 'update', fail)
            receipt = client.post('/merge/update', params={'ids': ids},
                                  data={'field': 'setall', 'value': '0'})
            assert receipt.status_code == 202
            ctx.work.command(lambda: None)
            status = client.get(receipt.json()['status_url'])
            assert status.status_code == 200 and status.json() == {'status': 'failed'}
            assert 'Private' not in status.text
            assert client.get('/merge/update', params={'ids': ids}).json() == {'status': 'failed'}
        assert calls == [1]
        assert json.loads(store.actions.get_draft(ids).params_json)['excluded'] == []
        saved = complete_merge_update(client, '/merge/update?ids=' + ids,
                                     data={'field': 'setall', 'value': '0'})
        assert '0 / 1' in saved.text
        assert json.loads(store.actions.get_draft(ids).params_json)['excluded'] == ['k:one|artist']
        assert client.get('/merge/update', params={'job_id': 999999}).status_code == 404
        other = ctx.jobs.create(kind='library')
        assert client.get('/merge/update', params={'job_id': other.id}).status_code == 404
        other.done = True
