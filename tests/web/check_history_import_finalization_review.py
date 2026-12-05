"""Independent upload-to-saved-history checks under the worker reader boundary."""
import json
from threading import get_ident

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from yt_playlist.library import spotify_data, takeout
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('source', ['takeout', 'spotify'])
def test_uploaded_history_parses_on_reader_and_publishes_attributable_idempotent_results(
        file_backed_store, monkeypatch, record_property, source):
    store = file_backed_store
    account = store.accounts.upsert_account('Review', None, True)
    store.tracks.upsert_track('known-source', 'Known Song', 'Known Artist', duration_s=180)
    acquired, publications = [], []
    app = create_app(store, lambda: {account: FakeClient()},
                     now_fn=lambda: 1800000000., background_work=False)
    work = app.state.ctx.work

    def phase(operation):
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                work.coordinator.current, get_ident())

    module, parser = ((takeout, 'load_watch_history') if source == 'takeout' else
                      (spotify_data, 'prepare_streaming_history'))
    original_parse = getattr(module, parser)

    def parse(*args, **kwargs):
        acquired.append(phase(parser))
        return original_parse(*args, **kwargs)

    monkeypatch.setattr(module, parser, parse)
    for method in ('append_event', 'record_takeout_import', 'store_spotify_receipt'):
        original = getattr(store.history.repository, method)

        def publish(*args, _original=original, _method=method, **kwargs):
            publications.append(phase(_method))
            return _original(*args, **kwargs)

        monkeypatch.setattr(store.history.repository, method, publish)

    entries = []
    for day in range(1, 5):
        known = day == 1
        title, artist = ('Known Song', 'Known Artist') if known else ('Unknown Song', 'Unmatched Artist')
        stamp = f'2024-01-{day:02}T10:00:00Z'
        if source == 'takeout':
            entries.append({'header': 'YouTube Music', 'title': 'Watched ' + title,
                'titleUrl': 'https://music.youtube.com/watch?v=' + ('known-source' if known else 'outside-source'),
                'subtitles': [{'name': artist + ' - Topic'}], 'time': stamp})
        else:
            entries.append({'ts': stamp, 'ms_played': 180000,
                'master_metadata_track_name': title, 'master_metadata_album_artist_name': artist,
                'spotify_track_uri': 'spotify:track:' + ('known' if known else 'outside')})
    payload = json.dumps(entries).encode()
    with TestClient(app, base_url='http://localhost') as client:
        endpoint = '/import/' + source
        response = client.post(endpoint, files={'file': ('history.json', payload, 'application/json')})
        assert response.status_code == 200, response.text
        status = client.get('/import/history/status', params={'source': source},
                            headers={'accept': 'application/json'}).json()
        job = app.state.ctx.jobs.get(status['job_id'])
        record_property('initial_response', response.text)
        record_property('initial_status', status)
        record_property('initial_report', job.result)
        record_property('provider_phases', acquired)
        record_property('publication_phases', publications)
        assert status['done'] and status['outcome'] == 'complete' and not status['error'], status
        assert job.result['report']['matched'] == 1 and job.result['report']['unmatched'] == 3
        assert job.result['seeded'] == 1
        assert response.headers['HX-Retarget'] == '#' + source + '-import-block'
        events = store.history.event_play_counts(account)
        assert sum(events.values()) == 1, events
        artists = store.discovery.get_discovered_artists()
        assert [row['artist'] for row in artists] == ['Unmatched Artist']
        assert store.settings.get_setting(source + '_imported_at') == '1800000000.0'
        if source == 'spotify':
            assert store.history.repository.spotify_receipt_counts() == {account: 4}
            assert store.discovery.repository.spotify_origin_accounts() == {account}
        else:
            assert store.history.takeout_history_stats()['artists'] == 1
        repeated = client.post(endpoint, files={'file': ('history.json', payload, 'application/json')})
        assert repeated.status_code == 200, repeated.text
        status = client.get('/import/history/status', params={'source': source},
                            headers={'accept': 'application/json'}).json()
        second = app.state.ctx.jobs.get(status['job_id'])
        assert status['done'] and status['outcome'] == 'complete' and not status['error'], status
        assert second.result['report']['events_added'] == 0
        assert store.history.event_play_counts(account) == events
        assert [row['artist'] for row in store.discovery.get_discovered_artists()] == ['Unmatched Artist']
        assert all(row[1:3] == (1, True) for row in acquired)
        assert publications and all(row[1:3] == (0, True) for row in publications)
        assert len({row[-1] for row in acquired + publications}) == 1
        record_property('entry_point', endpoint)
        record_property('repeated_report', second.result)
        record_property('saved_event_counts', events)
        record_property('saved_discovery_artists', [row['artist'] for row in artists])
