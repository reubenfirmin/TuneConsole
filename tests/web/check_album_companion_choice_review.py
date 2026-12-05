"""Independent ordinary album companion capture and saved-playlist observation."""
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.home_fixture_support import without_metadata_providers
from tests.test_music_search import wait_for_projection
from yt_playlist.core import album_choice_capture
from yt_playlist.library.album_catalog import remember_album
from yt_playlist.rec import choice_evidence
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.usefixtures('without_metadata_providers')


@contextmanager
def held_background_read(app, store, enabled):
    if not enabled:
        yield {'held': False}
        return
    entered, release = Event(), Event()
    observed = {'held': True}

    def calculate():
        observed['query_only'] = store.conn.execute('PRAGMA query_only').fetchone()[0]
        assert observed['query_only'] == 1
        entered.set()
        assert release.wait(15), 'review harness did not release background read'

    future = app.state.ctx.work.coordinator.submit(calculate, name='review held read')
    try:
        assert entered.wait(5)
        yield observed
        assert not future.done(), 'HTTP/save evidence was inspected after background read finished'
    finally:
        release.set()
        future.result(5)


@pytest.mark.parametrize('hold_read', [False, True], ids=['uncontended', 'during-background-read'])
def test_album_companion_form_saves_the_offered_recordings_and_original_choice(
        file_backed_store, record_property, hold_read):
    store = file_backed_store
    account = store.accounts.upsert_account('main', None, True)
    browse = 'MPREcompanionreview'
    album = {'title': 'The review record', 'artists': [{'name': 'Review artist'}],
             'tracks': [{'videoId': f'companion-{i}', 'title': f'Song {i}',
                         'artists': [{'name': 'Review artist'}], 'duration': '3:00'}
                        for i in range(12)]}
    remote = FakeClient(albums={browse: album},
                        catalog={item['videoId']: item for item in album['tracks']})
    remember_album(store, browse, album)
    companion = store.charts.album_tracks_detail(browse)
    assert len(companion) == 12 and all(item['recording_id'] for item in companion)
    expected_order = [item['recording_id'] for item in companion]
    context = choice_evidence.freeze_context(store, {'at': 900, 'layers': {}})
    pool = store.rec_ledger.evidence().artifact(album_choice_capture.pool([
        {'browse_id': browse, 'title': album['title'], 'artist': 'Review artist',
         'companion': companion, 'score': .8}]))
    store.rec_proposals.put_proposals('album_prepared',
        {'built_at': 900, 'album_pool': pool, 'context': context}, 900)
    app = create_app(store, lambda: {account: remote},
                     now_fn=lambda: 1000., background_work=False)
    with TestClient(app, base_url='http://localhost') as client, \
            held_background_read(app, store, hold_read) as background:
        page = client.get('/album', params={'browse': browse})
        assert page.status_code == 200
        assert 'Continue from this record · 12 tracks' in page.text
        assert 'Save &amp; play companion mix' in page.text
        assert page.context['companion'] == companion
        recipe = page.context['companion_recipe']
        opportunity = recipe['opportunity_id']
        assert opportunity and recipe['option_id'] == 'companion'
        held = choice_evidence.opportunity(store, opportunity)
        assert held and held['format'] == 'mixes'
        assert held['options'][0]['intent'] == 'album_companion'
        requests = ThreadPoolExecutor(max_workers=1)
        try:
            response = requests.submit(client.post, '/home/generate', data={
                'name': 'Around The review record', 'tracks': json.dumps(companion),
                'recipe': json.dumps(recipe)}, headers={'HX-Request': 'true'}).result(5)
        finally:
            requests.shutdown(wait=False)
        assert response.status_code == 200, response.text
        destination = response.headers.get('HX-Redirect')
        assert destination, response.text
        pid = int(destination.rsplit('/', 1)[-1])
        saved = store.charts.playlist_tracks_detail(pid)
        assert [item['recording_id'] for item in saved] == expected_order
        wait_for_projection(lambda: sorted(row['kind'] for row in
            store.rec_ledger.evidence().records('response')
            if row['opportunity_id'] == opportunity), ['choice', 'save'])
        responses = [row for row in store.rec_ledger.evidence().records('response')
                     if row['opportunity_id'] == opportunity]
        assert all(row['option_id'] == 'companion' for row in responses)
        assert all(row['details']['playlist_id'] == pid for row in responses)
        scope = store.playlists.get_playlist(pid).playlist_scope_id
        saved_recipe = store.playlist_recipes.get_recipe(scope)
        assert saved_recipe['opportunity_id'] == opportunity
        record_property('observed', json.dumps({'entry': 'GET /album then displayed POST /home/generate',
            'opportunity': opportunity, 'held': held, 'destination': destination,
            'expected_recordings': expected_order,
            'saved_recordings': [item['recording_id'] for item in saved],
            'responses': responses, 'pending': list(store.choice_capture.file.rows()),
            'background_read': background,
            'retained_recipe': saved_recipe,
            'controlled': ['prepared pool', 'catalog response', 'clock', 'no connected audio client']}))
