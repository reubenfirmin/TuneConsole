"""Explicit live provider capture and replay on an isolated actual Library."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.repos import catalog_query


CAPTURE = Path('build/test-reports/provider-recording-genres/test-0001/provider-genre-live.json')


def test_capture_live_provider_genres():
    if managed_database() is not None:
        pytest.skip('Live provider requests run on the host; managed snapshots have no network')
    from tests.library_image.manager import Manager
    from yt_playlist import egress
    from yt_playlist.providers import acousticbrainz, deezer

    manager = Manager()
    with manager.pinned() as (baseline, _pin):
        database = manager.volume / 'baselines' / baseline['id'] / 'state.db'
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA query_only=ON')
            subjects = [dict(row) for row in conn.execute(
                f'WITH scope AS ({catalog_query.LIBRARY_RECORDINGS_SQL}) '
                'SELECT r.id recording_id,c.id,title,artist,r.mb_recording_id '
                'FROM scope JOIN recordings r ON r.id=scope.recording_id '
                'JOIN (SELECT recording_id,MIN(id) id FROM track_sources GROUP BY recording_id) c '
                'ON c.recording_id=r.id WHERE r.id IN (14643,13520,8152,5934)')]
    egress.install()
    report = {'baseline': baseline['id'], 'scope': 'catalog_query.LIBRARY_RECORDINGS_SQL', 'results': []}
    CAPTURE.parent.mkdir(parents=True, exist_ok=True)
    for subject in subjects:
        provider = acousticbrainz if subject['recording_id'] in (14643, 13520) else deezer
        responses = {}
        boundary = provider._iao
        original = boundary.get_url if provider is acousticbrainz else boundary.get

        def get(url):
            response = original(url)
            responses[url] = response
            return response

        from unittest.mock import patch
        with patch.object(boundary, 'get_url' if provider is acousticbrainz else 'get', get):
            result = provider.probe(subject)
        row = {'provider': provider.name, 'subject': subject, 'responses': responses,
               'genre_tags': result.genre_tags,
               'genre_observations': [obs.payload() for obs in result.observations
                                      if obs.field.startswith('genre_') or obs.field == 'tags']}
        report['results'].append(row)
        CAPTURE.write_text(json.dumps(report, indent=2))
        print(json.dumps({key: row[key] for key in ('provider', 'subject', 'genre_tags')}), flush=True)
    assert all(any(row['genre_tags'] for row in report['results'] if row['provider'] == provider)
               for provider in ('acousticbrainz', 'deezer')), 'No positive live example for one provider'


def test_replay_recording_genres_in_actual_library(monkeypatch):
    report = {'results': []}
    database = managed_database(report=report)
    capture = report_file(CAPTURE.name)
    if database is None or not capture.exists():
        pytest.skip('Requires the managed Library snapshot and live capture')
    from yt_playlist.core.store import Store
    from yt_playlist.providers import acousticbrainz, deezer, waterfall

    store = Store(database)
    with closing(store.conn):
        store.init_schema()
        for row in json.loads(capture.read_text())['results']:
            provider = acousticbrainz if row['provider'] == 'acousticbrainz' else deezer
            entry = row['subject']['id']
            track = store.tracks.track_for_waterfall(entry)
            assert track['recording_id'] == row['subject']['recording_id']
            monkeypatch.setattr(provider._iao, 'get_url' if provider is acousticbrainz else 'get',
                                lambda url, saved=row['responses']: saved[url])
            config = [{'name': provider.name, 'enabled': True}]
            events = []
            waterfall.run_waterfall(store, [track], config, events.append,
                registry={provider.name: provider}, reuse_completed=False, include_artwork=False)
            answer = store.enrichment_state.enrichment_attempts(track['identity_key'])[provider.name]
            assert answer['status'] == 'found', events
            assert answer['genre_tags'] == tuple(row['genre_tags'])
            if row['genre_tags']:
                assert answer['fields'].get('genre'), (track, answer)
            observations = store.enrichment_state.metadata_observations(track['identity_key'])
            assert any(obs['provider'] == provider.name and (obs['field'].startswith('genre_')
                       or obs['field'] == 'tags') for obs in observations)
            report['results'].append({'provider': provider.name, 'subject': row['subject'],
                'answer': answer, 'selected': store.tracks.get_track_enrichment(entry)})
        with store._lock:
            report['chart'] = store.enrichment_reports.provider_outcomes()
        counts = {row['provider']: row for row in report['chart']['providers']}
        assert counts['acousticbrainz']['offered'] >= 2
        assert counts['deezer']['offered'] >= 1
    report_file('provider-genre-library-replay.json').write_text(json.dumps(report, indent=2))
    print(json.dumps(report['results'], indent=2))
