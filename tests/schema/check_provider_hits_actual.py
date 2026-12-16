"""Actual-library investigations of Wikidata coverage and Discogs suggestions.

Capture with the library manager's --report build/test-reports/provider-hits,
then run test_live_wikidata_sample on the host for a bounded vendor comparison.
Captures are read-only. Persistence replays initialize only a private managed
snapshot and use captured provider responses. No check controls playback.
"""
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
from random import Random
from yt_playlist.core import sqlite as sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.controllers.enrichment_reports import EnrichmentReports
from yt_playlist.repos import metadata_runtime_files
from yt_playlist.core.provider_queries import recording_mbid
from yt_playlist.repos import catalog_query, worker_settings
from yt_playlist.repos.enrichment_reports import EnrichmentReportsRepo


def test_capture_provider_hits():
    report = {}
    database = managed_database(report=report)
    if database is None:
        pytest.skip('Requires a managed, read-only actual-library snapshot')
    try:
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA query_only=ON')
            conn.execute('BEGIN')
            db = SimpleNamespace(conn=conn, _lock=threading.RLock(), _read_only=True)
            facts = EnrichmentReportsRepo(db).provider_outcome_facts()
            prepared = []
            controller = EnrichmentReports(SimpleNamespace(
                provider_outcome_facts=lambda: facts,
                save_missing_provider_outcomes=prepared.extend),
                lambda kind, owner, revision, **options: metadata_runtime_files.read(
                    conn, kind, owner, revision, missing=options.get('missing', False)))
            report['chart'] = controller.provider_outcomes()
            report['unsaved_summary_count'] = len(prepared)
            summarized = {(recording, provider): [(at, found, genre)]
                          for recording, provider, at, found, genre in prepared}
            report['configuration'] = facts['configuration']
            report['scope'] = 'catalog_query.LIBRARY_RECORDINGS_SQL'
            tracks = {}
            for track in facts['tracks'].values():
                tracks.setdefault(track['recording_id'], track)
            details = {row['id']: dict(row) for row in conn.execute(
                'SELECT r.id,r.effective_title title,r.effective_artist artist,'
                'r.effective_mb_recording_id mb_recording_id FROM recordings r')}
            run_rows = {}
            for rec_id, run_id, completed_at, is_refresh in conn.execute(
                    'SELECT recording_id,run_id,completed_at,is_refresh '
                    'FROM recording_enrichment_runs ORDER BY recording_id,position'):
                run_rows.setdefault(rec_id, []).append((run_id, completed_at, is_refresh))
            windows = {}
            for recording in tracks:
                history = run_rows.get(recording, [])
                if not history or history[-1][0] != facts['run_id'] or history[-1][2] != 1:
                    continue
                current = [index for index, event in enumerate(history)
                           if event[0] == facts['run_id'] and event[2] == 1]
                windows[recording] = (history[current[0] - 1][1] if current[0] else float('-inf'),
                                      history[current[-1]][1])
            report['providers'] = {}
            for provider in ('wikidata', 'discogs'):
                counts, statuses, fields, examples = Counter(), Counter(), Counter(), []
                misses, field_examples = [], {}
                outcomes_by_rec = {}
                for rec_id, completed_at, found, offered_genre in conn.execute(
                        'SELECT recording_id,completed_at,found,offered_genre '
                        'FROM enrichment_provider_outcomes WHERE provider=? ORDER BY recording_id,position',
                        (provider,)):
                    outcomes_by_rec.setdefault(rec_id, []).append((completed_at, bool(found), offered_genre))
                states = [dict(row) for row in conn.execute(
                    f'WITH scope AS ({catalog_query.LIBRARY_RECORDINGS_SQL}) '
                    'SELECT s.*,p.metadata_provider_id provider_id FROM scope '
                    'JOIN enrichment_provider_state s ON s.recording_id=scope.recording_id '
                    'JOIN enrichment_provider_config p ON p.provider=s.provider WHERE s.provider=? '
                    'ORDER BY s.recording_id', (provider,))]
                for state in states:
                    statuses[state['status']] += 1
                    recording = state['recording_id']
                    known = bool(recording_mbid(tracks[recording].get('mb_recording_id')))
                    counts['with_mbid' if known else 'without_mbid'] += 1
                    outcomes = outcomes_by_rec.get(recording) or summarized.get((recording, provider), [])
                    window = windows.get(recording)
                    current = [value for value in outcomes if window and window[0] < value[0] <= window[1]]
                    if current:
                        counts['current_run_completed'] += 1
                        counts['current_run_offered_any_field'] += bool(current[-1][1])
                        counts['current_run_offered_genre'] += bool(current[-1][2])
                        counts['current_run_with_mbid' if known else 'current_run_without_mbid'] += 1
                        if known and not current[-1][1]:
                            misses.append(details[recording])
                    if state['status'] != 'found':
                        continue
                    data = metadata_runtime_files.read(conn, 'alternatives',
                        (recording, state['provider_id']), float(state['at']), missing=True)
                    if data is None:
                        counts['found_answer_expired_or_missing'] += 1
                        continue
                    counts['retained_found_answers'] += 1
                    prefix = 'current_run_' if current and current[-1][0] == state['at'] else 'other_'
                    counts[prefix + 'retained_answers'] += 1
                    for field, value in data.get('fields', {}).items():
                        if value not in (None, '', [], {}):
                            fields[prefix + field] += 1
                            field_examples.setdefault(field, details[recording] | {'answer': data})
                    if len(examples) < 5:
                        examples.append(details[recording] | {'answer': data,
                            'selected_genre': tracks[recording]['genre'],
                            'selected_genre_provider': facts['sources'].get((recording, None, 'genre'))})
                from yt_playlist.core.native_metadata_policy import source_key as native_source_key
                native = [dict(row) for row in conn.execute(
                    'SELECT s.* FROM rec_musical_sources s WHERE s.provider=? ORDER BY s.scope,s.entity_id',
                    (provider,))]
                scopes, native_examples = Counter(), []
                for source in native:
                    scopes[source['scope']] += 1
                    if source['accepted_run'] == facts['run_id']:
                        scopes['current_run_' + source['scope']] += 1
                    if source['scope'] == 'recording' or len(native_examples) < 4:
                        file_key = native_source_key(source['provider'], source['scope'], source['entity_id'])
                        data = metadata_runtime_files.read(conn, 'native', (file_key,),
                                                          source['revision'], missing=True)
                        linked = [dict(row) for row in conn.execute(
                            'SELECT r.id,r.effective_title title,r.effective_artist artist,'
                            'r.effective_mb_recording_id mb_recording_id FROM rec_musical_links l '
                            'JOIN recordings r ON r.id=l.recording_id WHERE l.source_id=?',
                            (source['id'],))]
                        native_examples.append({key: source[key] for key in (
                            'id', 'scope', 'entity_id', 'revision', 'accepted_run', 'accepted_at')}
                            | {'data': data, 'linked': linked})
                owners = Counter()
                provider_id = next(state['provider_id'] for state in states)
                for field, count in conn.execute(
                        f'WITH scope AS ({catalog_query.LIBRARY_RECORDINGS_SQL}) '
                        'SELECT s.field,count(*) FROM scope '
                        'JOIN field_metadata_selections s ON s.recording_id=scope.recording_id '
                        'WHERE s.runtime_provider_id=? GROUP BY s.field', (provider_id,)):
                    owners[field] += count
                report['providers'][provider] = {
                    'states': dict(statuses), 'counts': dict(counts), 'fields': dict(fields),
                    'examples': examples, 'field_examples': field_examples,
                    'native_scopes': dict(scopes), 'native_examples': native_examples,
                    'recording_field_lineage': dict(owners),
                    'spaced_current_id_misses': misses[::max(1, len(misses) // 12)][:12]}
            assert report['chart']['providers']
    finally:
        report_file('provider-hits.json').write_text(json.dumps(report, indent=2,
            default=lambda value: value.hex() if isinstance(value, bytes) else str(value)))
    print(json.dumps({key: value for key, value in report.items()
                      if key in ('chart', 'configuration', 'scope')}, indent=2))
    print(json.dumps({provider: {key: value for key, value in data.items()
                                if key in ('states', 'counts', 'fields', 'native_scopes', 'recording_field_lineage')}
                      for provider, data in report['providers'].items()}, indent=2))


def test_live_wikidata_sample():
    capture = Path('build/test-reports/provider-hits/test-0001/provider-hits.json')
    if managed_database() is not None or not capture.exists():
        pytest.skip('Host-only bounded live check after the managed capture')
    from yt_playlist import egress
    from yt_playlist.integrations.wikidata import WikidataIAO
    from yt_playlist.integrations.base import IntegrationUnavailable
    from yt_playlist.providers import wikidata

    egress.install()
    data = json.loads(capture.read_text())
    sample = data['providers']['wikidata']['spaced_current_id_misses']
    sample += [data['providers']['wikidata']['field_examples']['genre'] | {'control': True}]
    results = []
    try:
        for track in sample:
            try:
                rows = WikidataIAO().genres('recording', track['mb_recording_id'])
                result = wikidata.project(rows, track['mb_recording_id'])
                entry = {key: value for key, value in track.items() if key != 'answer'}
                entry.update(rows=rows, genre_tags=result.genre_tags,
                             linked_entity=wikidata.matched_entity(rows, track['mb_recording_id']))
                results.append(entry)
                print(json.dumps(entry), flush=True)
            except IntegrationUnavailable as error:
                results.append({'id': track['id'], 'unavailable': str(error),
                                'detail': repr(error.__cause__)})
                print(json.dumps(results[-1]), flush=True)
    finally:
        capture.with_name('wikidata-live-sample.json').write_text(json.dumps(results, indent=2))
    assert results and not any('unavailable' in row for row in results)


def test_capture_selected_discogs_fields():
    report = {}
    database = managed_database(report=report)
    if database is None:
        pytest.skip('Requires the managed actual-library snapshot')
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        scope = f'WITH scope AS ({catalog_query.LIBRARY_RECORDINGS_SQL}) '
        report['selected_item_fields'] = [dict(row) for row in conn.execute(scope +
            'SELECT f.field,count(DISTINCT t.recording_id) recordings FROM scope '
            'JOIN track_sources t ON t.recording_id=scope.recording_id '
            "JOIN item_field_sources f ON f.entry_id=t.id WHERE f.source='discogs' GROUP BY f.field")]
        report['artist_credit_observations'] = [dict(row) for row in conn.execute(scope +
            'SELECT a.is_selected,count(DISTINCT t.recording_id) recordings FROM scope '
            'JOIN track_sources t ON t.recording_id=scope.recording_id '
            'JOIN artist_credit_observations a ON a.entry_id=t.id '
            "WHERE a.source='discogs' GROUP BY a.is_selected")]
        selected = [dict(row) for row in conn.execute(scope +
            'SELECT t.recording_id,t.id,t.title,t.artist,t.mb_year,f.source FROM scope '
            'JOIN catalog_tracks t ON t.recording_id=scope.recording_id '
            'JOIN item_field_sources f ON f.entry_id=t.id '
            "WHERE f.source='discogs' AND f.field='mb_year'")]
        report['selected_year_examples'] = selected[:6]
    report_file('discogs-selected-fields.json').write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2), flush=True)


def test_capture_musicbrainz_identification():
    report = {}
    database = managed_database(report=report)
    if database is None:
        pytest.skip('Requires the managed actual-library snapshot')
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        active = worker_settings.read(conn, 'enrich_active_run_id')
        run_rows = {}
        for rec_id, run_id, completed_at, is_refresh in conn.execute(
                'SELECT recording_id,run_id,completed_at,is_refresh '
                'FROM recording_enrichment_runs ORDER BY recording_id,position'):
            run_rows.setdefault(rec_id, []).append((run_id, completed_at, is_refresh))
        rows = [dict(row) for row in conn.execute(
            f'WITH scope AS ({catalog_query.LIBRARY_RECORDINGS_SQL}) '
            'SELECT r.id,r.effective_title title,r.effective_artist artist,'
            'r.effective_mb_recording_id mbid,'
            's.status,s.at,s.outcomes,p.metadata_provider_id provider_id FROM scope '
            'JOIN recordings r ON r.id=scope.recording_id '
            "LEFT JOIN enrichment_provider_state s ON s.recording_id=r.id AND s.provider='musicbrainz' "
            "LEFT JOIN enrichment_provider_config p ON p.provider='musicbrainz' ORDER BY r.id")]
        populations, current, fields, statuses, misses = Counter(), Counter(), Counter(), Counter(), []
        for row in rows:
            known = bool(recording_mbid(row['mbid']))
            populations['with_mbid' if known else 'without_mbid'] += 1
            statuses[row['status'] or 'no_state'] += 1
            outcomes = json.loads(row['outcomes'] or '[]')
            answer = None
            if row['status'] == 'found':
                answer = metadata_runtime_files.read(conn, 'alternatives', (row['id'], row['provider_id']),
                                                     float(row['at']), missing=True)
            if not outcomes and row['status'] in ('found', 'no_match'):
                outcomes = [[row['at'], row['status'] == 'found',
                             answer.get('fields', {}).get('genre') if answer else None]]
            history = run_rows.get(row['id'], [])
            if not history or history[-1][0] != active or history[-1][2] != 1:
                continue
            indices = [i for i, event in enumerate(history) if event[0] == active and event[2] == 1]
            start = history[indices[0] - 1][1] if indices[0] else float('-inf')
            end = history[indices[-1]][1]
            checks = [value for value in outcomes if start < value[0] <= end]
            if not checks:
                continue
            current['completed_checks'] += 1
            current['currently_has_mbid' if known else 'currently_without_mbid'] += 1
            checked_at, offered, genre = checks[-1]
            if not offered:
                current['returned_no_fields_or_mbid'] += 1
                if len(misses) < 8:
                    misses.append({key: row[key] for key in ('id', 'title', 'artist', 'mbid')})
            elif answer and row['at'] == checked_at:
                got_id = bool(recording_mbid(answer.get('fields', {}).get('mb_recording_id')))
                current['returned_valid_mbid' if got_id else 'returned_fields_without_valid_mbid'] += 1
                fields.update(answer.get('fields', {}).keys())
            else:
                current['successful_check_detailed_answer_superseded_or_missing'] += 1
        report.update(run_id=active, population=dict(populations), statuses=dict(statuses),
                      current_run=dict(current), current_returned_fields=dict(fields), miss_examples=misses)
    report_file('musicbrainz-identification.json').write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2), flush=True)


WIKIDATA_100_CAPTURE = Path('build/test-reports/wikidata-100/test-0001/wikidata-100-input.json')


def test_capture_wikidata_100():
    """Sample distinct Library MBIDs without conditioning on past provider outcomes."""
    from yt_playlist.controllers.genres import Genres
    from yt_playlist.providers import genres
    from yt_playlist.repos.genres import GenreRepo

    report = {}
    database = managed_database(report=report)
    if database is None:
        pytest.skip('Requires the managed actual-library snapshot')
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        rows = conn.execute(
            f'WITH scope AS ({catalog_query.LIBRARY_RECORDINGS_SQL}) '
            'SELECT r.id,r.effective_title title,r.effective_artist artist,'
            'r.effective_mb_recording_id mb_recording_id,r.effective_genre_key genre '
            'FROM scope JOIN recordings r ON r.id=scope.recording_id ORDER BY r.id').fetchall()
        by_mbid = {}
        for row in rows:
            identity = recording_mbid(row['mb_recording_id'])
            if identity:
                by_mbid.setdefault(identity, dict(row) | {'mb_recording_id': identity})
        db = SimpleNamespace(conn=conn, _lock=threading.RLock(), _read_only=True)
        matcher = genres.snapshot(SimpleNamespace(genres=Genres(GenreRepo(db))))
        report.update(
            scope='catalog_query.LIBRARY_RECORDINGS_SQL',
            sample_method='Random(1882).sample over sorted distinct valid Library recording MBIDs',
            seed=1882, library_recordings=len(rows), distinct_valid_mbids=len(by_mbid),
            matcher={'canon': dict(matcher.canon), 'keys': dict(matcher.keys)},
            tracks=[by_mbid[identity] for identity in Random(1882).sample(sorted(by_mbid), 100)],
            positive_control={
                'title': 'When I Was Done Dying', 'artist': 'Dan Deacon',
                'mb_recording_id': '99b441a2-9071-405f-a5ce-c432bf450d65',
                'expected_entity': 'Q141148153'})
    assert len({track['mb_recording_id'] for track in report['tracks']}) == 100
    report_file('wikidata-100-input.json').write_text(json.dumps(report, indent=2))
    print(json.dumps({key: report[key] for key in (
        'managed_library', 'scope', 'sample_method', 'library_recordings', 'distinct_valid_mbids')}, indent=2))


def test_live_wikidata_100():
    """Measure direct recording links, native genres, and enabled mappings separately."""
    if managed_database() is not None or not WIKIDATA_100_CAPTURE.exists():
        pytest.skip('Host-only live check after test_capture_wikidata_100')
    from yt_playlist import egress
    from yt_playlist.providers.enrichment_genres import ranked_labels
    from yt_playlist.integrations.base import IntegrationUnavailable
    from yt_playlist.integrations.wikidata import WikidataIAO, MAX_ROWS
    from yt_playlist.providers import genres, wikidata

    capture = json.loads(WIKIDATA_100_CAPTURE.read_text())
    matcher = genres.GenreMatcher.from_values(capture['matcher']['canon'], capture['matcher']['keys'])
    report = {key: value for key, value in capture.items() if key not in ('tracks', 'matcher')}
    report.update(started_at=datetime.now(timezone.utc).isoformat(), results=[], counts={})
    destination = WIKIDATA_100_CAPTURE.with_name('wikidata-100-results.json')
    iao = WikidataIAO()
    egress.install()

    def inspect(track):
        entry = dict(track)
        started = time.perf_counter()
        try:
            rows = iao.genres('recording', track['mb_recording_id'])
            entry['rows'] = rows
            entry['linked_entities'] = sorted({row['item']['value'] for row in rows})
            entry['genre_entities'] = sorted({row['genre']['value'] for row in rows if row.get('genre')})
            result = wikidata.project(rows, track['mb_recording_id'])
            entry['raw_genre_labels'] = list(result.genre_tags)
            entry['mapped_genres'] = ranked_labels(result.genre_tags, matcher)
            if len(rows) >= MAX_ROWS:
                entry['outcome'] = 'truncated'
            elif not rows:
                entry['outcome'] = 'no_linked_item'
            elif not wikidata.matched_entity(rows, track['mb_recording_id']):
                entry['outcome'] = 'ambiguous_items'
            elif not entry['genre_entities']:
                entry['outcome'] = 'linked_without_genre'
            elif not entry['raw_genre_labels']:
                entry['outcome'] = 'genre_without_english_label'
            elif not entry['mapped_genres']:
                entry['outcome'] = 'unmapped_genre'
            else:
                entry['outcome'] = 'mapped_genre'
        except IntegrationUnavailable as error:
            entry.update(outcome='unavailable', reason=str(error), detail=repr(error.__cause__))
        entry['seconds'] = round(time.perf_counter() - started, 3)
        return entry

    try:
        report['control_result'] = inspect(capture['positive_control'])
        for index, track in enumerate(capture['tracks'], 1):
            entry = inspect(track)
            report['results'].append(entry)
            report['counts'] = dict(Counter(row['outcome'] for row in report['results']))
            destination.write_text(json.dumps(report, indent=2))
            print(f'{index}/100: {entry["artist"]} / {entry["title"]}: {entry["outcome"]}', flush=True)
    finally:
        report['finished_at'] = datetime.now(timezone.utc).isoformat()
        destination.write_text(json.dumps(report, indent=2))
    print(json.dumps({'counts': report['counts'], 'control': report['control_result']}, indent=2), flush=True)
    assert len(report['results']) == 100
    assert report['counts'].get('unavailable', 0) == 0, 'Unavailable requests are not coverage misses'
    assert report['control_result']['outcome'] == 'mapped_genre'
    assert report['control_result']['linked_entities'] == ['http://www.wikidata.org/entity/Q141148153']


def test_live_wikidata_catalog():
    """Inspect Wikidata's own MB-linked populations, without selecting Library MBIDs."""
    if managed_database() is not None:
        pytest.skip('Host-only read-only vendor analysis')
    import urllib.parse
    import urllib.request

    from yt_playlist import egress
    from yt_playlist.integrations.base import RateLimiter
    from yt_playlist.integrations.wikidata import API, USER_AGENT

    destination = Path('build/test-reports/wikidata-catalog.json')
    destination.parent.mkdir(parents=True, exist_ok=True)
    report = {'started_at': datetime.now(timezone.utc).isoformat(), 'queries': {}}
    prefixes = '''PREFIX wd: <http://www.wikidata.org/entity/>
    PREFIX wdt: <http://www.wikidata.org/prop/direct/>
    PREFIX p: <http://www.wikidata.org/prop/>
    PREFIX ps: <http://www.wikidata.org/prop/statement/>
    PREFIX pq: <http://www.wikidata.org/prop/qualifier/>
    PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>\n'''
    pacer = RateLimiter(1)
    egress.install()

    def query(name, text):
        sparql = prefixes + text
        request = urllib.request.Request(API + '?' + urllib.parse.urlencode({
            'query': sparql, 'format': 'json', 'timeout': 20000}), headers={
            'User-Agent': USER_AGENT, 'Accept': 'application/sparql-results+json'})
        pacer.wait()
        started = time.perf_counter()
        entry = {'query': sparql}
        try:
            with urllib.request.urlopen(request, timeout=25) as response:
                data = json.loads(response.read())
                entry.update(status=response.status, rows=data['results']['bindings'])
        except Exception as error:
            entry.update(error=repr(error))
            if hasattr(error, 'close'):
                error.close()
        entry['seconds'] = round(time.perf_counter() - started, 3)
        report['queries'][name] = entry
        destination.write_text(json.dumps(report, indent=2))
        print(json.dumps({name: entry}), flush=True)
        return entry

    try:
        for kind, property_id in (
                ('recording', 'P4404'), ('work', 'P435'), ('release_group', 'P436'), ('artist', 'P434')):
            query(kind + '_total', f'''SELECT (COUNT(DISTINCT ?item) AS ?items)
                (COUNT(?mbid) AS ?identifier_links) WHERE {{ ?item wdt:{property_id} ?mbid . }}''')
            query(kind + '_with_genre', f'''SELECT (COUNT(DISTINCT ?item) AS ?items)
                WHERE {{ ?item wdt:{property_id} ?mbid ; wdt:P136 ?genre . }}''')
            query(kind + '_examples', f'''SELECT ?item ?mbid ?itemLabel ?genre ?genreLabel
                WHERE {{ ?item wdt:{property_id} ?mbid ; wdt:P136 ?genre .
                    OPTIONAL {{ ?item rdfs:label ?itemLabel . FILTER(LANG(?itemLabel)="en") }}
                    OPTIONAL {{ ?genre rdfs:label ?genreLabel . FILTER(LANG(?genreLabel)="en") }}
                }} LIMIT 12''')
        query('tracklist_recording_links', '''SELECT (COUNT(*) AS ?identifier_links)
            (COUNT(DISTINCT ?track) AS ?track_items) (COUNT(DISTINCT ?release) AS ?release_items)
            WHERE { ?release p:P658 ?statement . ?statement ps:P658 ?track ; pq:P4404 ?mbid . }''')
        query('tracklist_examples', '''SELECT ?release ?track ?mbid ?trackLabel ?genre ?genreLabel
            WHERE { ?release p:P658 ?statement . ?statement ps:P658 ?track ; pq:P4404 ?mbid .
                OPTIONAL { ?track rdfs:label ?trackLabel . FILTER(LANG(?trackLabel)="en") }
                OPTIONAL { ?track wdt:P136 ?genre .
                    OPTIONAL { ?genre rdfs:label ?genreLabel . FILTER(LANG(?genreLabel)="en") } }
            } LIMIT 12''')
    finally:
        report['finished_at'] = datetime.now(timezone.utc).isoformat()
        destination.write_text(json.dumps(report, indent=2))
    assert all('error' not in entry for entry in report['queries'].values()), 'Inspect incomplete vendor queries'


def test_live_wikidata_works_100():
    """Compare verified recording/work links with the same 100 direct-ID checks.

    Work claims are reported as work evidence, not published as recording genres.
    A performance relationship alone does not prove that a remix or cover keeps
    the original work's musical style.
    """
    if managed_database() is not None or not WIKIDATA_100_CAPTURE.exists():
        pytest.skip('Host-only experiment after test_capture_wikidata_100')
    import urllib.parse
    import urllib.request

    from yt_playlist import egress
    from yt_playlist.providers.enrichment_genres import ranked_labels
    from yt_playlist.integrations.base import IntegrationUnavailable
    from yt_playlist.integrations.musicbrainz import MusicBrainzIAO
    from yt_playlist.integrations.wikidata import API, USER_AGENT
    from yt_playlist.providers import genres, musicbrainz

    capture = json.loads(WIKIDATA_100_CAPTURE.read_text())
    matcher = genres.GenreMatcher.from_values(capture['matcher']['canon'], capture['matcher']['keys'])
    destination = WIKIDATA_100_CAPTURE.with_name('wikidata-work-results.json')
    report = {'started_at': datetime.now(timezone.utc).isoformat(),
              'sample_input': str(WIKIDATA_100_CAPTURE), 'recordings': []}
    iao = MusicBrainzIAO()
    egress.install()
    for index, track in enumerate(capture['tracks'], 1):
        entry = dict(track, works=[])
        try:
            for attempt in range(3):
                try:
                    recording = iao.get('recording/' + track['mb_recording_id'],
                                        {'inc': 'artist-credits+work-rels', 'fmt': 'json'})
                    break
                except IntegrationUnavailable as error:
                    if attempt == 2:
                        raise
                    wait = max(0, error.retry_at - time.time()) + .1
                    print(f'MusicBrainz temporarily unavailable; retrying after {wait:.1f}s', flush=True)
                    time.sleep(wait)
            entry['musicbrainz'] = recording
            entry['identity_matches'] = musicbrainz.matches_recording(
                recording, track['title'], track['artist'])
            if not entry['identity_matches']:
                entry['outcome'] = 'identity_mismatch'
            else:
                for relation in recording.get('relations') or []:
                    work = relation.get('work') or {}
                    if (relation.get('target-type') == 'work' and relation.get('type') == 'performance'
                            and recording_mbid(work.get('id'))):
                        entry['works'].append({'id': work['id'], 'title': work.get('title'),
                                               'relation': relation})
                entry['outcome'] = 'has_work' if entry['works'] else 'no_work_relation'
        except IntegrationUnavailable as error:
            entry.update(outcome='unavailable', reason=str(error), detail=repr(error.__cause__))
        report['recordings'].append(entry)
        destination.write_text(json.dumps(report, indent=2))
        print(f'{index}/100: {track["artist"]} / {track["title"]}: {entry["outcome"]}', flush=True)

    work_ids = sorted({work['id'] for row in report['recordings'] for work in row['works']})
    values = ' '.join(json.dumps(identity) for identity in work_ids)
    query = '''PREFIX wdt: <http://www.wikidata.org/prop/direct/>
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        SELECT DISTINCT ?mbid ?item ?itemLabel ?genre ?genreLabel ?type WHERE {
          VALUES ?mbid { %s }
          ?item wdt:P435 ?mbid .
          OPTIONAL { ?item rdfs:label ?itemLabel . FILTER(LANG(?itemLabel)="en") }
          OPTIONAL { ?item wdt:P31 ?type }
          OPTIONAL { ?item wdt:P136 ?genre .
            OPTIONAL { ?genre rdfs:label ?genreLabel . FILTER(LANG(?genreLabel)="en") }
          }
        } LIMIT 2001''' % values
    report['wikidata_query'] = query
    rows = []
    if work_ids:
        request = urllib.request.Request(API + '?' + urllib.parse.urlencode(
            {'query': query, 'format': 'json', 'timeout': 20000}), headers={
                'User-Agent': USER_AGENT, 'Accept': 'application/sparql-results+json'})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                rows = json.load(response)['results']['bindings']
                report['wikidata_status'] = response.status
        except Exception as error:
            report['wikidata_error'] = repr(error)
            if hasattr(error, 'close'):
                error.close()
    report['wikidata_rows'] = rows
    for entry in report['recordings']:
        labels = []
        entry['linked_items'] = []
        for work in entry['works']:
            work_rows = [row for row in rows if row['mbid']['value'] == work['id']]
            work['wikidata_rows'] = work_rows
            items = sorted({row['item']['value'] for row in work_rows})
            work['ambiguous_items'] = len(items) > 1
            entry['linked_items'].extend(items)
            work['raw_genres'] = list(dict.fromkeys(row['genreLabel']['value'] for row in work_rows
                                                   if row.get('genreLabel')))
            work['mapped_genres'] = ranked_labels(work['raw_genres'], matcher)
            if not work['ambiguous_items']:
                labels.extend(work['raw_genres'])
        entry['mapped_work_genres'] = ranked_labels(labels, matcher)
    report['counts'] = {
        'recordings': len(report['recordings']),
        **dict(Counter(row['outcome'] for row in report['recordings'])),
        'distinct_works': len(work_ids),
        'recordings_with_wikidata_work': sum(bool(row['linked_items']) for row in report['recordings']),
        'recordings_with_raw_work_genre': sum(any(work['raw_genres'] for work in row['works'])
                                              for row in report['recordings']),
        'recordings_with_mapped_work_genre': sum(bool(row['mapped_work_genres'])
                                                 for row in report['recordings'])}
    report['finished_at'] = datetime.now(timezone.utc).isoformat()
    destination.write_text(json.dumps(report, indent=2))
    print(json.dumps({'counts': report['counts'], 'mapped_examples': [
        {key: row[key] for key in ('title', 'artist', 'mb_recording_id', 'mapped_work_genres')}
        for row in report['recordings'] if row['mapped_work_genres']]}, indent=2), flush=True)
    assert len(rows) < 2001, 'Wikidata results were truncated'
    assert 'wikidata_error' not in report, 'Wikidata failure is not a coverage miss'
    assert report['counts'].get('unavailable', 0) == 0, 'Unavailable MB reads are not coverage misses'


def test_live_discogs_single_genres():
    """Read actual single/EP examples already linked to the captured Library."""
    if managed_database() is not None or not WIKIDATA_100_CAPTURE.exists():
        pytest.skip('Host-only vendor check using the captured Library baseline')
    from tests.library_image.manager import Manager
    from yt_playlist import egress
    from yt_playlist.providers.enrichment_genres import ranked_labels
    from yt_playlist.controllers.genres import Genres
    from yt_playlist.providers import discogs, genres
    from yt_playlist.repos.genres import GenreRepo
    from yt_playlist.repos.settings import SettingsRepo

    capture = json.loads(WIKIDATA_100_CAPTURE.read_text())
    manager = Manager()
    # Keep the existing credential in memory, never in exports, output or logs.
    with manager.pinned(baseline=capture['managed_library']['id']) as (baseline, pin):
        database = manager.volume / 'baselines' / baseline['id'] / 'state.db'
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA query_only=ON')
            db = SimpleNamespace(conn=conn, _lock=threading.RLock(), _read_only=True)
            tok = SettingsRepo(db).get_setting('discogs_token')
            matcher = genres.snapshot(SimpleNamespace(genres=Genres(GenreRepo(db))))
    # The managed replay mounts this directory as its persistent report folder.
    destination = Path('build/test-reports/discogs-single-library/test-0001/discogs-single-genres.json')
    destination.parent.mkdir(parents=True, exist_ok=True)
    report = {'started_at': datetime.now(timezone.utc).isoformat(), 'results': []}
    egress.install()
    for identity, title, artist, allowed in (
            (1000797, "The Drugs Don't Work", 'The Verve', False),
            (1000808, "The Drugs Don't Work", 'The Verve', False),
            (1000845, 'Heart', 'Pet Shop Boys', True),
            (10006291, 'Milk Plus', 'Recondite', False)):
        release = discogs.release_details(identity, tok=tok)
        candidate = {'id': identity, 'title': artist + ' - ' + release['title'],
                     'genre': release.get('genres', []), 'style': release.get('styles', []),
                     'year': release.get('year')}
        labels, observations = [], []
        year = discogs.project([(candidate, release)], title, artist,
                               observations=observations, genre_tags=labels)
        result = {'release_id': identity, 'input_title': title, 'input_artist': artist,
                  'release': release, 'candidate': candidate, 'year': year, 'genre_tags': labels,
                  'mapped_genres': ranked_labels(labels, matcher),
                  'genre_basis': observations[0].match_evidence['genre_basis'],
                  'expected_admission': allowed}
        report['results'].append(result)
        destination.write_text(json.dumps(report, indent=2))
        print(json.dumps({key: value for key, value in result.items() if key != 'release'}), flush=True)
    report['finished_at'] = datetime.now(timezone.utc).isoformat()
    destination.write_text(json.dumps(report, indent=2))
    assert all(bool(row['mapped_genres']) == row['expected_admission'] for row in report['results'])


def test_replay_discogs_single_in_library(monkeypatch):
    """Replay the live Discogs single response through normal catalog persistence."""
    report = {}
    database = managed_database(report=report)
    capture_path = report_file('discogs-single-genres.json')
    if database is None or not capture_path.exists():
        pytest.skip('Requires a private Library snapshot and captured live Discogs responses')
    from yt_playlist.composition.store import Store
    from yt_playlist.providers import discogs, waterfall

    capture = json.loads(capture_path.read_text())
    single = next(row for row in capture['results'] if row['release_id'] == 1000845)
    store = Store(database)
    with closing(store.conn):
        store.init_schema()
        subject = store.conn.execute(
            f'WITH scope AS ({catalog_query.LIBRARY_RECORDINGS_SQL}) '
            'SELECT c.id,c.recording_id FROM scope JOIN catalog_tracks c USING(recording_id) '
            'WHERE c.title=? AND c.artist=? ORDER BY c.id',
            (single['input_title'], single['input_artist'])).fetchone()
        assert subject is not None
        entry, recording = subject['id'], subject['recording_id']
        report['entry_id'], report['recording_id'] = entry, recording
        report['before'] = store.tracks.get_track_enrichment(entry)
        monkeypatch.setattr(discogs, '_search', lambda *args: [single['candidate']])
        monkeypatch.setattr(discogs, 'release_details', lambda *args, **kwargs: single['release'])
        done = waterfall.run_waterfall(store, [store.tracks.track_for_waterfall(entry)],
            [{'name': 'discogs', 'enabled': True}], lambda event: None,
            registry={'discogs': discogs}, run_id='discogs-single-library-replay')
        assert done == [entry]
        state = store.enrichment_state.enrichment_provider_state(recording, include_previous=True)['discogs']
        report.update(after=store.tracks.get_track_enrichment(entry), answer=state,
                      genre_tags=list(state['genre_tags']))
        assert state['genre_tags'] == ('Synth-pop', 'Electronic')
        assert state['fields']['genre'] == 'Synth-Pop'
        observations = store.enrichment_state.metadata_observations(
            store.tracks.track_for_waterfall(entry)['identity_key'])
        report['native_observations'] = [row for row in observations if row['provider'] == 'discogs'
                                         and row['provenance']['entity_id'] == '1000845']
        assert any(row['provenance']['match_evidence'].get('genre_basis') == 'verified_single_track'
                   for row in report['native_observations'])
    report_file('discogs-single-library-replay.json').write_text(json.dumps(report, indent=2))
    print(json.dumps({key: report[key] for key in ('entry_id', 'recording_id', 'before', 'after', 'genre_tags')}))


def test_replay_wikidata_work_in_library(monkeypatch):
    """Run the captured 100-song sample through production selection and storage."""
    import re
    from urllib.parse import parse_qs, urlsplit
    from tests.providers.test_wikidata import install
    from yt_playlist.composition.store import Store
    from yt_playlist.providers import musicbrainz, waterfall, wikidata

    report = {'scope': 'catalog_query.LIBRARY_RECORDINGS_SQL',
              'transport': 'captured live MusicBrainz and Wikidata responses', 'results': []}
    database = managed_database(report=report)
    work_path = report_file('wikidata-work-results.json')
    direct_path = report_file('wikidata-100-results.json')
    if database is None or not work_path.exists() or not direct_path.exists():
        pytest.skip('Requires a private Library snapshot and captured 100-track responses')
    works = json.loads(work_path.read_text())
    direct = json.loads(direct_path.read_text())
    recording_rows = {row['mb_recording_id']: row['rows'] for row in direct['results']}
    details = {row['mb_recording_id']: row['musicbrainz'] for row in works['recordings']}
    work_rows = {}
    known_works = {work['id'] for row in works['recordings'] for work in row['works']}
    for row in works['wikidata_rows']:
        work_rows.setdefault(row['mbid']['value'], []).append(row)
    calls = []

    def fetch(request, **kwargs):
        query = parse_qs(urlsplit(request.full_url).query)['query'][0]
        identity = re.search(r'VALUES \?mbid \{ "([^"]+)"', query).group(1)
        if 'wdt:P435' in query:
            assert identity in known_works, 'No captured answer for this work'
            rows = work_rows.get(identity, [])
            calls.append(('work', identity))
        else:
            rows = recording_rows[identity]
            calls.append(('recording', identity))
        return rows

    install(monkeypatch, fetch, clock=[time.time()])
    monkeypatch.setattr(musicbrainz, 'enrichment_details', lambda reference, **kwargs: details[reference])
    store = Store(database)
    with closing(store.conn):
        store.init_schema()
        for sample in works['recordings']:
            subject = store.conn.execute(
                f'WITH scope AS ({catalog_query.LIBRARY_RECORDINGS_SQL}) '
                'SELECT c.id,c.recording_id FROM scope JOIN catalog_tracks c USING(recording_id) '
                'WHERE c.recording_id=? ORDER BY c.id LIMIT 1', (sample['id'],)).fetchone()
            assert subject is not None
            entry, recording = subject['id'], subject['recording_id']
            track = store.tracks.track_for_waterfall(entry)
            assert (track['title'], track['artist'], track['mb_recording_id']) == (
                sample['title'], sample['artist'], sample['mb_recording_id'])
            before = store.tracks.get_track_enrichment(entry)
            done = waterfall.run_waterfall(store, [track], [{'name': 'wikidata', 'enabled': True}],
                lambda event: None, registry={'wikidata': wikidata}, run_id='wikidata-work-library-replay')
            assert done == [entry]
            answer = store.enrichment_state.enrichment_provider_state(recording, include_previous=True)['wikidata']
            observations = store.enrichment_state.metadata_observations(track['identity_key'])
            report['results'].append({'entry_id': entry, 'recording_id': recording,
                'title': track['title'], 'artist': track['artist'], 'before': before,
                'after': store.tracks.get_track_enrichment(entry), 'answer': answer,
                'native_observations': [row for row in observations if row['provider'] == 'wikidata']})
    report['calls'] = calls
    selected = {row['title']: row['answer']['fields']['genre'] for row in report['results']
                if row['answer']['fields'].get('genre')}
    report['selected'] = selected
    report_file('wikidata-work-library-replay.json').write_text(json.dumps(report, indent=2))
    print(json.dumps({'recordings': len(report['results']), 'selected': selected,
                      'recording_requests': sum(kind == 'recording' for kind, identity in calls),
                      'work_requests': sum(kind == 'work' for kind, identity in calls)}))
    # These three captured recordings have no established version exclusions;
    # Pearl's Girl's DJ-mix membership alone does not establish a partial take.
    # The other mapped song claims belong to live recordings, including U2's
    # Mysterious Ways, and must not enter the recording's Wikidata answer.
    assert selected == {'To Lose My Life': 'Post-Punk Revival', 'Jessica': 'Southern Rock',
                        "Pearl's Girl": 'Trance'}
    for row in report['results']:
        if row['title'] not in selected:
            assert row['before'][0] == row['after'][0], row['title']
        else:
            assert any(observation['field'] == 'tags' and observation['provenance']['scope'] == 'work'
                       for observation in row['native_observations'])
