"""Live Wikidata coverage for every genre gap with a known MBID in a private library.

Capture uses the offline library manager; the live check reads only its exported
IDs, titles, artists and enabled vocabulary, without opening a database:

./scripts/test-library.py run --report build/test-reports/wikidata-input -- pytest tests/bench_wikidata.py::test_capture_genre_gaps -s --no-cov
uv run pytest tests/bench_wikidata.py::test_live_incremental_genre_coverage -s --no-cov
"""
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist import egress
from yt_playlist.core.store import Store
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.providers import genres, wikidata
from yt_playlist.repos.recording_library import ENRICHMENT_SQL

CAPTURE = Path('build/test-reports/wikidata-input/test-0001/wikidata-input.json')


def test_capture_genre_gaps():
    report = {}
    database = managed_database(report=report)
    if database is None:
        pytest.skip('Live vendor check requires scripts/test-library.py and a private library snapshot')
    store = Store(database)
    with closing(store.conn):
        store.init_schema()
        matcher = genres.snapshot(store)
        population = store.conn.execute(f'''
            SELECT count(*),sum(r.effective_mb_recording_id IS NOT NULL),
                   sum(r.effective_mb_recording_id IS NOT NULL AND r.effective_genre_key IS NULL)
            FROM ({ENRICHMENT_SQL}) s JOIN recordings r ON r.id=s.recording_id
        ''').fetchone()
        report['population'] = dict(zip(('enrichment_recordings', 'known_mbids', 'genre_gaps_with_mbid'), population))
        tracks = store.conn.execute(f'''
            SELECT min(e.id) id,r.id recording_id,r.effective_mb_recording_id mb_recording_id,
                   r.effective_title title,r.effective_artist artist
            FROM ({ENRICHMENT_SQL}) s JOIN recordings r ON r.id=s.recording_id
            JOIN track_sources e ON e.recording_id=r.id
            WHERE r.effective_mb_recording_id IS NOT NULL AND r.effective_genre_key IS NULL
            GROUP BY r.id ORDER BY r.id
        ''').fetchall()
        report['tracks'] = [dict(row) for row in tracks]
        for track in report['tracks']:
            track['verified_artist'] = store.artists.enrichment_artist(track['id'], track['mb_recording_id'])
        report['matcher'] = dict(canon=dict(matcher.canon), keys=dict(matcher.keys))
        report_file('wikidata-input.json').write_text(json.dumps(report, indent=2))
        assert len(tracks) == population[2]
        print(json.dumps(report['population']), flush=True)


def test_live_incremental_genre_coverage():
    if managed_database() is not None or not CAPTURE.exists():
        pytest.skip('Run on the host after the managed capture documented above')
    report = json.loads(CAPTURE.read_text())
    vocabulary = report.pop('matcher')
    matcher = genres.GenreMatcher.from_values(vocabulary['canon'], vocabulary['keys'])
    tracks = report.pop('tracks')
    egress.install()
    report['results'], counts = [], Counter()
    for index, track in enumerate(tracks, 1):
        item, started = dict(track), time.perf_counter()
        try:
            # Replay only the captured read; live vendor access and projection are unchanged.
            captured = SimpleNamespace(artists=SimpleNamespace(
                enrichment_artist=lambda entry, recording: track['verified_artist']
                    if (entry, recording) == (track['id'], track['mb_recording_id']) else None))
            result = wikidata.probe(item, captured)
            from yt_playlist.controllers.enrichment_genres import ranked_labels
            labels = ranked_labels(result.genre_tags, matcher)
            item['fields'] = {'genre': labels[0]} if labels else {}
            item['evidence'] = [row.payload() for row in result.observations]
            if labels:
                scope = result.observations[-1].scope
                counts[scope] += 1
                item['outcome'] = scope
            else:
                item['outcome'] = 'no_recognized_genre'
        except IntegrationUnavailable as error:
            item['outcome'] = 'deferred'
            item['reason'], item['retry_at'] = str(error), error.retry_at
            item['transport_detail'] = repr(error.__context__)
        item['seconds'] = time.perf_counter() - started
        report['results'].append(item)
        report['incremental_coverage'] = dict(recording=counts['recording'], artist=counts['artist'])
        report['outcomes'] = dict(Counter(row['outcome'] for row in report['results']))
        Path('build/test-reports/wikidata-coverage.json').write_text(json.dumps(report, indent=2))
        print(f'{index}/{len(tracks)}: {item["recording_id"]} {item["outcome"]} {item["seconds"]:.2f}s', flush=True)
    assert len(report['results']) == report['population']['genre_gaps_with_mbid']
    assert report['outcomes'].get('deferred', 0) == 0, 'Coverage remains unknown for deferred requests; see report'
    print(json.dumps({key: value for key, value in report.items() if key != 'results'}), flush=True)
