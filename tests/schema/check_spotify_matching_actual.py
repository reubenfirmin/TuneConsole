"""Opt-in #1987 repair through the real importer on a managed private library."""
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import zipfile

from fastapi.testclient import TestClient
import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.library.spotify_data import prepare_streaming_history
from yt_playlist.web.app import create_app


def _original_history():
    roots = {Path('/home/rfirmin/Downloads')}
    roots.update(Path(line.split()[4].replace('\\040', ' '))
                 for line in Path('/proc/self/mountinfo').read_text().splitlines())
    for export in sorted({file for root in roots for file in root.glob('my_spotify_data*.zip')}):
        with zipfile.ZipFile(export) as archive:
            if any(member.filename.rsplit('/', 1)[-1].lower().startswith('streaming_history_audio_')
                   for member in archive.infolist()):
                return export
    raise AssertionError('Mount the original Spotify exports read-only')


def _receipts(store):
    return {(row['account_id'], row['track_uri'], row['ended_at']): dict(row)
            for row in store.conn.execute('SELECT * FROM spotify_history_listens')}


def _import_through_http(store, raw):
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        response = client.post('/import/spotify/v2', files={
            'file': ('original-spotify-history.zip', raw, 'application/zip')})
        status = client.get('/import/history/status?source=spotify',
                            headers={'Accept': 'application/json'}).json()
        job = app.state.ctx.jobs.latest('history_import', {'source': 'spotify'})
        report_file('spotify-history-response.json').write_text(json.dumps({
            'http_status': response.status_code, 'response': response.text,
            'job_status': status,
        }, indent=2) + '\n')
        assert response.status_code == 200
        assert 'Spotify import complete' in response.text, status
        assert status['done'] and status['outcome'] == 'complete', status
        assert job.done and job.outcome == 'complete'
        report_file('spotify-history-entry.html').write_text(response.text)
        return job.result['report']


def test_original_receipts_are_repaired_and_later_catalog_changes_retry_without_export(monkeypatch):
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.1.21.dev0')
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires the managed actual library and original exports')
    source = _original_history()
    raw = source.read_bytes()
    rows, quality = prepare_streaming_history(raw)
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        job = store.settings.spotify_import_job()
        assert job['status'] == 'interrupted' and len(job['source']['playlists']) == 69
        assert 'prepared' not in job and 'preview_token' not in job
        before = _receipts(store)
        library = set(store.rec_query.library_keys())
        matcher = store.tracks.recording_matcher()
        candidates = {}
        for row in rows:
            if row['spotify_uri'] not in candidates:
                candidates[row['spotify_uri']] = matcher.catalog(row)
        outside = [(row, candidates[row['spotify_uri']]['match']) for row in rows
                   if candidates[row['spotify_uri']]['match']
                   and candidates[row['spotify_uri']]['match']['identity_key'] not in library]
        assert outside, 'Exercise known catalog recordings without prior Library membership'
        evidence.update(export=source.name, original_receipts=len(before),
            original_attributed=sum(row['event_id'] is not None for row in before.values()),
            catalog_without_library=len(outside), entry='/import/spotify/v2')
        report_file('spotify-matching-repair.json').write_text(json.dumps(evidence, indent=2) + '\n')
        report = _import_through_http(store, raw)
        after = _receipts(store)
        assert before.keys() == after.keys()
        assert report['listens_added'] == 0
        for key, row in before.items():
            if row['event_id'] is not None:
                assert after[key]['event_id'] == row['event_id']
        attached = [row for key, row in after.items()
                    if before[key]['event_id'] is None and row['event_id'] is not None]
        assert attached
        events = {row['id']: dict(row) for row in store.conn.execute(
            'SELECT id,recording_id,played_at FROM play_events')}
        assert all(abs(events[row['event_id']]['played_at'] - row['ended_at']) <= 2 for row in attached)
        chosen, recording = outside[0]
        receipt = after[report['identity_id'], chosen['spotify_uri'], chosen['ts']]
        assert events[receipt['event_id']]['recording_id'] == recording['recording_id']
        assert recording['identity_key'] in store.rec_query.library_keys()
        unresolved = next(row for row in rows if candidates[row['spotify_uri']]['status'] == 'unmatched')
        uri = unresolved['spotify_uri']
        dates = {row['ts'] for row in rows if row['spotify_uri'] == uri}
        document, = store.history.repository.spotify_source_documents()
        retained = store.history._spotify_sources(document)
        assert retained[uri]['title'] == unresolved['title']
        assert all(set(value) <= {'title','artist','album','artists','duration_s','provider_title'}
                   for value in retained.values())
        assert store.history.reconcile_spotify(store.tracks.recording_matcher) == 0
        evidence.update(export=source.name, quality=quality, original_receipts=len(before),
            import_result=report, repaired_receipts=len(attached), catalog_without_library=len(outside),
            original_attributed=sum(row['event_id'] is not None for row in before.values()),
            current_attributed=sum(row['event_id'] is not None for row in after.values()),
            matcher_outcomes=dict(Counter(result['status'] for result in candidates.values())),
            later_source={key: unresolved[key] for key in ('title','artist','spotify_uri')})
    # Restart, replace/delete the report, then add ordinary catalog evidence.
    # The recurring repair needs only the retained descriptions and receipts.
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        assert store.history.reconcile_spotify(store.tracks.recording_matcher) == 0
        account = report['identity_id']
        store.settings.save_spotify_import_job(dict(status='done', account_id=account, report={}))
        store.settings.delete_setting('spotify_library_import_job')
        store.tracks.observe_track('qa-1987-later', unresolved['title'], unresolved['artist'],
                                   album=unresolved.get('album'))
        assert store.history.reconcile_spotify(store.tracks.recording_matcher) > 0
        repaired = _receipts(store)
        actual = [events['played_at'] for events in store.conn.execute('''
            SELECT e.played_at FROM spotify_history_listens s JOIN play_events e ON e.id=s.event_id
            WHERE s.account_id=? AND s.track_uri=? ORDER BY s.ended_at
        ''', (account, uri))]
        assert len(actual) == len(dates)
        assert all(any(abs(at - expected) <= 2 for expected in dates) for at in actual)
        assert repaired.keys() == before.keys()
        assert store.history.reconcile_spotify(store.tracks.recording_matcher) == 0
        again = _import_through_http(store, raw)
        assert again['events_added'] == again['listens_added'] == 0
        evidence['retry_without_export'] = dict(occurrences=len(actual), original_dates_preserved=True,
                                               receipts=len(repaired), reimport=again)
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
    report_file('spotify-matching-repair.json').write_text(json.dumps(evidence, indent=2) + '\n')
    print('Repaired', len(attached), 'existing receipts; new catalog evidence later attached', len(actual))
