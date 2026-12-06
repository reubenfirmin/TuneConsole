"""Independent receipt association across queued edits and playlist groups."""
import json
from threading import Event

from fastapi.testclient import TestClient

from yt_playlist.web.app import create_app


def test_queued_receipts_render_their_own_saved_result_and_latest_stays_in_group(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    first_track = store.tracks.upsert_track('one', 'One', 'Artist', None, 180)
    second_track = store.tracks.upsert_track('two', 'Two', 'Artist', None, 180)
    groups = []
    for suffix, track in [('first', first_track), ('second', second_track)]:
        ids = []
        for side in ('A', 'B'):
            playlist = store.playlists.upsert_playlist(account, suffix + side,
                suffix + ' ' + side, 1, 'h', 1.)
            store.playlists.set_playlist_tracks(playlist, [track])
            ids.append(playlist)
        groups.append(','.join(map(str, ids)))
    app = create_app(store, dict, background_work=False)
    held, release = Event(), Event()

    def hold_writer():
        held.set()
        assert release.wait(20)

    with TestClient(app, base_url='http://localhost') as client:
        for ids in groups:
            assert client.get('/merge', params={'ids': ids}).status_code == 200
        holding = app.state.ctx.work.submit(hold_writer)
        try:
            assert held.wait(5)
            receipts = []
            for ids, included in [(groups[0], '0'), (groups[1], '0'), (groups[0], '1')]:
                response = client.post('/merge/update', params={'ids': ids},
                                       data={'field': 'setall', 'value': included})
                assert response.status_code == 202
                receipts.append(response.json())
            assert len({receipt['job_id'] for receipt in receipts}) == 3
            for receipt in receipts:
                assert client.get(receipt['status_url']).status_code == 202
            assert not holding.done()
        finally:
            release.set()
            holding.result(5)
        app.state.ctx.work.command(lambda: None)
        # Read in reverse completion order: an old receipt must retain its result.
        third, second, first = [client.get(receipt['status_url']) for receipt in reversed(receipts)]
        assert '1 / 1' in third.text and 'One' in third.text and 'Two' not in third.text
        assert '0 / 1' in second.text and 'Two' in second.text and 'One' not in second.text
        assert '0 / 1' in first.text and 'One' in first.text and 'Two' not in first.text
        assert '1 / 1' in client.get('/merge/update', params={'ids': groups[0]}).text
        assert '0 / 1' in client.get('/merge/update', params={'ids': groups[1]}).text
        assert json.loads(store.actions.get_draft(groups[0]).params_json)['excluded'] == []
        assert json.loads(store.actions.get_draft(groups[1]).params_json)['excluded'] == ['v:two']
