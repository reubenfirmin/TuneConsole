"""Scheduled summary saves and actual HTTP file reads on a private real library."""
from collections import Counter
import hashlib
import json

from fastapi.testclient import TestClient
import pytest

from tests.check_summary_worker_finalization_review import scheduled_summaries
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.rec import taste_analysis
from yt_playlist.repos.catalog_query import LIBRARY_TRACKS_SQL
from yt_playlist.web.app import create_app


def test_scheduled_actual_summaries_publish_and_serve_exact_files_after_reopen(
        monkeypatch, caplog):
    report = {'entry': 'default projections periodic poll, normal pending dispatch, reopen, HTTP readers',
              'limits': 'Private actual-library snapshot; no installed write or playback'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store.open_current(path)
    try:
        now = report['managed_library']['created_at'] + 1
        old_summary = store.rec_proposals.library_taste_summary()
        old_manifest = store.listening_analytics.prepared()
        report['previous'] = {'summary_present': old_summary is not None,
                              'manifest_built_at': old_manifest and old_manifest.get('built_at')}
        expected = Counter()
        facets = store.conn.execute(
            f'SELECT DISTINCT t.identity_key,t.genre,COALESCE(l.plays,0) plays '
            f'FROM ({LIBRARY_TRACKS_SQL}) t LEFT JOIN listening_day_counts l '
            "ON l.identity_key=t.identity_key WHERE t.genre IS NOT NULL AND t.genre<>''").fetchall()
        for row in facets:
            expected[row['genre']] += 1 + row['plays']
        assert expected, 'The actual Library has no genre evidence to check'
        outside = store.conn.execute(
            f'SELECT t.identity_key,t.title,t.artist,t.genre FROM catalog_tracks t '
            f'WHERE t.genre<>\'\' AND NOT EXISTS (SELECT 1 FROM ({LIBRARY_TRACKS_SQL}) l '
            'WHERE l.recording_id=t.recording_id) LIMIT 1').fetchone()
        with monkeypatch.context() as scoped:
            result = scheduled_summaries(store, scoped, now, timeout=180)
        summary = result['library_consumer']
        manifest, edition = result['analytics'], result['edition']
        assert result['library_taste'] == summary
        assert summary['genre_plays'] == dict(expected)
        assert summary['breadth']['n_tagged'] > 0 and summary['genre_options']
        assert summary['eras'] and sum(row[1] for row in summary['eras']) == pytest.approx(1)
        assert manifest and manifest['built_at'] == now and manifest['available']
        assert manifest['chunks'] and edition is not None
        assert result['failures'].get('library_taste') == result['failures'].get('analytics') == 0
        assert result['turns'] and all(row[1:3] == (1, True) for row in result['turns'])
        assert result['publications'] and all(row[1:3] == (0, True) for row in result['publications'])
        report.update(summary=summary, manifest=manifest, edition=edition,
                      scope='catalog_query.LIBRARY_TRACKS_SQL before genre aggregation; listening_day_counts',
                      outside_library=dict(outside) if outside else None,
                      facets=len(facets), phases={'reads': result['turns'], 'writes': result['publications']},
                      failures=result['failures'], completed=result['completed'], warning_log=caplog.text)
        store.conn.close()
        store = Store.open_current(path)
        assert taste_analysis.library_summary(store) == summary
        assert store.listening_analytics.prepared() == manifest
        assert store.listening_analytics.prepared('listening_edition') == edition
        chunks, rows = {}, []
        for ref in manifest['chunks']:
            raw = store.listening_analytics.encoded('listening_chunk:' + ref['key'])
            assert raw is not None
            assert len(raw.encode()) == ref['bytes']
            assert hashlib.sha256(raw.encode()).hexdigest()[:24] == ref['key']
            chunk = json.loads(raw)
            assert chunk['columns'] == manifest['columns'] and chunk['rows']
            assert all(ref['from'] <= row[0] <= ref['until'] for row in chunk['rows'])
            chunks[ref['key']] = raw
            rows.extend(chunk['rows'])
        assert rows and [row[0] for row in rows] == sorted(row[0] for row in rows)
        monkeypatch.setattr(updatecheck, 'is_dev_install', lambda: True)
        app = create_app(store, dict, now_fn=lambda: now, background_work=False)
        with TestClient(app, base_url='http://localhost') as http:
            response = http.get('/charts/listening-data')
            assert response.status_code == 200 and response.json() == manifest
            assert response.headers['cache-control'] == 'no-store'
            for key, raw in chunks.items():
                response = http.get('/charts/listening-chunk/' + key)
                assert response.status_code == 200 and response.text == raw
                assert 'immutable' in response.headers['cache-control']
            assert http.get('/charts/listening-chunk/' + 'f' * 24).status_code == 404
            page = http.get('/charts?view=analytics')
            assert page.status_code == 200 and 'listening-analytics.js' in page.text
        columns = manifest['columns']
        report.update(exact_reopen=True, served_chunks=len(chunks), rows=len(rows),
                      first_row=rows[0], last_row=rows[-1],
                      totals={key: sum(row[columns.index(key)] for row in rows)
                              for key in ('plays', 'sightings', 'seconds')},
                      http={'manifest': 200, 'all_indexed_chunks': 200,
                            'unknown_chunk': 404, 'analytics_page': 200})
    finally:
        store.conn.close()
        report_file('/tmp/tuneconsole-root-review-2153-2154-actual.json').write_text(
            json.dumps(report, indent=2, default=str) + '\n')
