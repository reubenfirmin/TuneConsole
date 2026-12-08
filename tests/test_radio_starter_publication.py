"""Fresh On Air choices must survive ordinary HTTP reader admission."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event, get_ident

import pytest

from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from yt_playlist.repos import recommendation_setting_outputs
from yt_playlist.rec import choice_evidence, radio_startup
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('save_failure', [None, 'reserve', 'file', 'sql'])
def test_fresh_http_starters_are_usable_before_the_save_queue_catches_up(
        file_backed_store, monkeypatch, record_property, save_failure):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    for index in range(4):
        store.tracks.upsert_track(f'starter-{index}', f'Song {index}', f'Artist {index}',
                                  duration_s=180, available=True, created_at=1)
    store.settings.set_setting('onboard_listening_format', 'radio')
    selections = []
    select = radio_startup.starter_tracks

    def observed_select(reader, *args, **kwargs):
        tracks, context, recurring = select(reader, *args, **kwargs)
        selections.append({'query_only': reader.conn.execute('PRAGMA query_only').fetchone()[0],
                           'recordings': [track['recording_id'] for track in tracks]})
        return tracks, context, recurring

    monkeypatch.setattr(radio_startup, 'starter_tracks', observed_select)
    app = create_app(store, lambda: {account: FakeClient()}, now_fn=lambda: 1000.,
                     background_work=False)
    work = app.state.ctx.work
    entered, release = Event(), Event()
    phases = []

    def hold_queue():
        entered.set()
        assert release.wait(15), 'Test did not release the save queue'

    def observe(name, target):
        def observed(*args, **kwargs):
            phases.append((name, store.conn.execute('PRAGMA query_only').fetchone()[0],
                           work.coordinator.current, get_ident()))
            if save_failure == name:
                raise OSError('Controlled save failure')
            return target(*args, **kwargs)
        return observed

    monkeypatch.setattr(recommendation_setting_outputs, 'prepare_record',
                        observe('prepare', recommendation_setting_outputs.prepare_record))
    monkeypatch.setattr(store.settings.repository, 'reserve_output_file',
                        observe('reserve', store.settings.repository.reserve_output_file))
    monkeypatch.setattr(store.settings.files, 'publish_reserved',
                        observe('file', store.settings.files.publish_reserved))
    monkeypatch.setattr(store.settings.repository, 'set_values',
                        observe('sql', store.settings.repository.set_values))
    with TestClient(app, base_url='http://localhost', raise_server_exceptions=False) as http:
        assert store.settings.get_setting('radio_seed_offer') is None
        work.start_worker(hold_queue, name='held-save-queue')
        assert entered.wait(5)
        try:
            with ThreadPoolExecutor(max_workers=1) as requests:
                response = requests.submit(http.get, '/radio/seeds').result(timeout=5)
            record_property('http_status', response.status_code)
            record_property('selections', selections)
            assert len(selections) == 1 and selections[0]['query_only'] == 1
            assert len(selections[0]['recordings']) == 4
            assert response.status_code == 200, response.text
            offered = response.json()
            assert offered['menu_id']
            assert [track['recording_id'] for track in offered['tracks']] == selections[0]['recordings']
            assert store.settings.get_setting('radio_seed_offer') is None
            assert not phases and not release.is_set()
            refreshed = http.get('/radio/seeds').json()
            assert refreshed['menu_id'] == offered['menu_id']
            assert [track['key'] for track in refreshed['tracks']] == [track['key'] for track in offered['tracks']]
            assert app.state.ctx.radio.bootstrap()['seedMenu'] == offered['menu_id']
            assert app.state.ctx.radio.starter_seed(offered['menu_id'], offered['tracks'][0]['key'])
            entry = http.post('/radio/seed', json={'menu_id': offered['menu_id'],
                              'recording_key': offered['tracks'][0]['key']})
            assert entry.status_code == 200, entry.text
            assert entry.json()['ok']
            assert entry.json()['entry']['recordingKey'] == offered['tracks'][0]['key']
            evidence = choice_evidence.opportunity(store, offered['menu_id'])
            assert [option['tracks'][0]['recording_id'] for option in evidence['options']] == selections[0]['recordings']
            assert len(selections) == 1
            assert app.state.ctx.radio.session is None
        finally:
            release.set()
        assert work.wait(10), 'Starter save did not drain'
        expected = [('prepare', 1, True), ('reserve', 0, True)]
        if save_failure != 'reserve':
            expected.append(('file', 1, True))
        if save_failure not in ('reserve', 'file'):
            expected.append(('sql', 0, True))
        assert [(name, query, current) for name, query, current, _ in phases] == expected
        assert len({thread for name, _, _, thread in phases if name in ('reserve', 'sql')}) == 1
        record_property('save_phases', phases)
        if save_failure:
            assert store.settings.get_setting('radio_seed_offer') is None
            refreshed = http.get('/radio/seeds').json()
            assert refreshed['menu_id'] == offered['menu_id']
            assert [track['key'] for track in refreshed['tracks']] == [track['key'] for track in offered['tracks']]
        else:
            saved = json.loads(store.settings.get_setting('radio_seed_offer'))
            assert saved['menu_id'] == offered['menu_id']
            assert saved['tracks'] == offered['tracks']

    if not save_failure:
        restarted = create_app(store, lambda: {account: FakeClient()}, now_fn=lambda: 1000.,
                               background_work=False)
        with TestClient(restarted, base_url='http://localhost') as http:
            assert restarted.state.ctx.radio.offer is None
            refreshed = http.get('/radio/seeds').json()
            assert refreshed['menu_id'] == offered['menu_id']
            assert [track['key'] for track in refreshed['tracks']] == [track['key'] for track in offered['tracks']]
            assert len(selections) == 1
