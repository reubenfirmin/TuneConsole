"""Explicit, read-only Wikidata yield diagnosis on a managed Library snapshot."""
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import metadata_runtime_files
from yt_playlist.core.metadata_file_contract import owner_key, revision_key
from yt_playlist.core.provider_queries import recording_mbid
from yt_playlist.core.store import Store
from yt_playlist.providers import genres, wikidata
from yt_playlist.repos import catalog_query, recording_relationships


REPORT = Path('build/test-reports/wikidata-yield/test-0001/wikidata-yield.json')


def test_diagnose_saved_work_blocks():
    report = {}
    database = managed_database(report=report)
    if database is None:
        pytest.skip('Requires a managed private Library snapshot')
    store = Store(database)
    with closing(store.conn), store._lock:
        store.init_schema()
        from yt_playlist.controllers.enrichment_configuration import provider_configuration
        from yt_playlist.providers.waterfall import REGISTRY
        configuration = provider_configuration(store, REGISTRY)
        saved = dict(store.conn.execute(
            "SELECT status,fingerprint FROM enrichment_provider_config WHERE provider='wikidata'").fetchone())
        store.conn.execute('PRAGMA query_only=ON')
        before = store.conn.total_changes
        scope = 'WITH scope AS (' + catalog_query.LIBRARY_RECORDINGS_SQL + ') '
        grouped = defaultdict(list)
        for row in store.conn.execute(scope + f'''
                SELECT r.id,r.mb_recording_id,l.status,l.evidence
                FROM scope JOIN recordings r ON r.id=scope.recording_id
                JOIN recording_relationships l ON l.recording_id=r.id
                WHERE l.kind='performance_of' AND {recording_relationships.CURRENT}
                ORDER BY r.id
        '''):
            grouped[row['id']].append(dict(row))
        reasons, examples = Counter(), defaultdict(list)
        for recording, rows in grouped.items():
            identity = recording_mbid(rows[0]['mb_recording_id'])
            if not identity:
                continue
            accepted = [row for row in rows if row['status'] == 'accepted']
            if any(row['status'] in ('rejected', 'withdrawn') for row in rows):
                reason = 'rejected_or_withdrawn'
            elif len(accepted) > 1:
                reason = 'multiple_accepted_works'
            elif accepted:
                evidence = json.loads(accepted[0]['evidence'])
                if evidence.get('recording_reference') == identity:
                    continue
                reason = 'different_recording_reference' if evidence.get('recording_reference') else 'no_recording_reference'
            else:
                continue
            reasons[reason] += 1
            if len(examples[reason]) < 3:
                examples[reason].append({'recording': recording, 'rows': rows})
        assert store.conn.total_changes == before
    report.update(reasons=dict(reasons), examples=dict(examples), configuration={
        'saved': saved, 'current': configuration['wikidata'],
        'matches': saved == configuration['wikidata']})
    report_file('wikidata-work-blocks.json').write_text(json.dumps(report, indent=2))
    print(json.dumps({'reasons': report['reasons'], 'configuration': report['configuration']}, indent=2))


def test_diagnose_wikidata_yield():
    report = {}
    database = managed_database(report=report)
    if database is None:
        pytest.skip('Requires a managed private Library snapshot')
    store = Store(database)
    with closing(store.conn), store._lock:
        store.init_schema()
        conn = store.conn
        report['chart'] = store.enrichment_reports.provider_outcomes()
        facts = store.enrichment_reports.repository.provider_outcome_facts()
        conn.execute('PRAGMA query_only=ON')
        before = conn.total_changes
        scope = 'WITH scope AS (' + catalog_query.LIBRARY_RECORDINGS_SQL + ') '
        subjects = {row['recording_id']: dict(row) for row in conn.execute(scope +
            'SELECT r.id recording_id,MIN(t.id) id,r.title,r.artist,r.mb_recording_id,r.genre_key genre '
            'FROM scope JOIN recordings r ON r.id=scope.recording_id '
            'JOIN track_sources t ON t.recording_id=r.id GROUP BY r.id ORDER BY r.id')}
        states = {row['recording_id']: dict(row) for row in conn.execute(scope +
            "SELECT s.* FROM scope JOIN enrichment_provider_state s ON s.recording_id=scope.recording_id "
            "WHERE s.provider='wikidata'")}
        provider = dict(conn.execute("SELECT * FROM enrichment_provider_config WHERE provider='wikidata'").fetchone())
        report['configuration'] = {key: provider[key] for key in ('status', 'fingerprint')}
        report['scope'] = 'catalog_query.LIBRARY_RECORDINGS_SQL'
        report['library_recordings'] = len(subjects)
        refs = {}
        for row in conn.execute("SELECT owner_id,file_address,content_digest,byte_size FROM collection_file_writes "
                "WHERE kind='runtime-metadata' AND selected=1 AND owner_id->>0 IN ('native','alternatives')"):
            kind, owner, revision, _ = json.loads(row['owner_id'])
            refs[kind, owner, revision] = tuple(row[key] for key in ('file_address', 'content_digest', 'byte_size'))
        root = metadata_runtime_files.directory(conn)

        def read(kind, owner, revision):
            return metadata_runtime_files.read_at(root, kind, owner, revision, missing=True,
                reference=refs.get((kind, owner_key(kind, owner), revision_key(revision))))

        native = defaultdict(list)
        documents, native_missing = {}, []
        for row in conn.execute(scope +
                'SELECT l.recording_id,s.source_key,s.scope,s.entity_id,s.revision FROM scope '
                'JOIN rec_musical_links l ON l.recording_id=scope.recording_id '
                "JOIN rec_musical_sources s ON s.source_key=l.source_key WHERE s.provider='wikidata'"):
            key = row['source_key']
            if key not in documents:
                documents[key] = read('native', (key,), row['revision'])
            body = documents[key]
            if body is None:
                native_missing.append(dict(row))
                continue
            raw = body.get('raw', [])
            lookup = body.get('observations', {}).get('genre_lookup', {})
            native[row['recording_id']].append({'scope': row['scope'], 'entity': row['entity_id'],
                'outcome': lookup.get('value', {}).get('outcome'),
                'at': body.get('at'), 'raw': raw})

        counts, outcomes, examples, details = Counter(), Counter(), defaultdict(list), []
        retry_errors, retry_examples = Counter(), []
        matcher = genres.snapshot(store)
        for recording, track in subjects.items():
            state = states.get(recording, {})
            identity = recording_mbid(track['mb_recording_id'])
            counts['valid_mbid' if identity else 'missing_or_invalid_mbid'] += 1
            counts['state_' + state.get('status', 'absent')] += 1
            counts['queued_with_mbid' if identity else 'queued_without_mbid'] += bool(state.get('queued'))
            answer = None
            if state.get('at') and state.get('status') != 'queued':
                answer = read('alternatives', (recording, provider['metadata_provider_id']), float(state['at']))
                counts['answer_present' if answer is not None else 'answer_missing'] += 1
            fields = (answer or {}).get('fields', {})
            tags = (answer or {}).get('genre_tags', [])
            if state.get('status') == 'retry':
                error = (answer or {}).get('error') or state.get('error') or '(no saved error)'
                retry_errors[error] += 1
                if len(retry_examples) < 10:
                    retry_examples.append({'track': track, 'state': state, 'answer': answer})
            counts['answer_genre'] += bool(fields.get('genre'))
            counts['answer_tags'] += bool(tags)
            counts['tags_without_recognized_genre'] += bool(tags) and not any(genres.match_tag(tag, matcher) for tag in tags)
            evidence = native[recording]
            for item in evidence:
                outcomes[item['scope'] + ':' + str(item['outcome'])] += 1
            candidate, blocked = recording_relationships.genre_work(conn, recording, identity) if identity else (None, False)
            if blocked:
                work_status = 'blocked_saved_work'
            elif candidate is None:
                work_status = 'no_saved_accepted_work'
            elif not wikidata.eligible_work(track, candidate):
                work_status = 'ineligible_saved_work'
            elif 'recording_disambiguation' not in candidate:
                work_status = 'saved_work_needs_version_evidence'
            else:
                work_status = 'eligible_saved_work'
            counts[work_status] += 1
            if fields.get('genre'):
                bucket = 'genre_offer'
            elif any(item['scope'] == 'work' for item in evidence):
                bucket = 'work_checked_without_genre'
            elif any(item['scope'] == 'recording' for item in evidence):
                bucket = 'recording_only_without_genre'
            else:
                bucket = 'no_native_evidence'
            item = {'track': track, 'state': state, 'fields': fields, 'genre_tags': tags,
                'selected_provider': facts['sources'].get((recording, None, 'genre')),
                'native': evidence, 'saved_work_status': work_status, 'saved_work': candidate}
            if len(examples[bucket]) < 12:
                examples[bucket].append(item)
            details.append(item)
        assert conn.total_changes == before
        report.update(counts=dict(counts), native_outcomes=dict(outcomes), native_missing=native_missing,
            examples=dict(examples), retry_errors=dict(retry_errors), retry_examples=retry_examples,
            details=details, read_only_changes=conn.total_changes - before)
    report_file('wikidata-yield.json').write_text(json.dumps(report, indent=2))
    print(json.dumps({key: report[key] for key in ('scope', 'library_recordings', 'configuration', 'counts', 'native_outcomes', 'retry_errors')}, indent=2))
    print(json.dumps([row for row in report['chart']['providers'] if row['provider'] == 'wikidata']))


def test_inspect_saved_yield_and_live_examples():
    if managed_database() is not None or not REPORT.exists():
        pytest.skip('Host-only analysis after the managed capture')
    from yt_playlist import egress
    from yt_playlist.providers import musicbrainz
    from yt_playlist.util import net
    from unittest.mock import patch

    report = json.loads(REPORT.read_text())
    details = report['details']
    excluded = [row for row in details if row['state'].get('status') == 'retry'
        and not wikidata.eligible_work(row['track'], {
            'work_reference': row['track']['mb_recording_id'], 'title': row['track']['title'], 'attributes': []})]
    offers = [row for row in details if row['fields'].get('genre')]
    summary = {
        'retry_titles_already_exclude_work': len(excluded),
        'offer_selection_owners': dict(Counter(row['selected_provider'] or '(no provider)' for row in offers)),
        'offers': [{key: row[key] for key in ('track', 'fields', 'genre_tags', 'selected_provider')} for row in offers],
        'unmapped': [{key: row[key] for key in ('track', 'genre_tags')} for row in details
                    if row['genre_tags'] and not row['fields'].get('genre')],
    }
    REPORT.with_name('wikidata-yield-summary.json').write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2), flush=True)
    # Include a failed lookup, a named version, an actual work miss and a known
    # positive. These are exported public recording identities, with no Store.
    selected = [report['retry_examples'][0]['track']]
    if excluded:
        selected.append(excluded[0]['track'])
    selected.append(report['examples']['work_checked_without_genre'][0]['track'])
    if offers:
        selected.append(offers[0]['track'])
    egress.install()
    original_details = musicbrainz.enrichment_details
    original_lookup = wikidata._iao.genres
    live = []
    for track in selected:
        item = {'track': track, 'requests': []}

        def details_read(reference, **kwargs):
            payload = original_details(reference, **kwargs)
            item['requests'].append({'kind': 'musicbrainz', 'reference': reference, 'response': payload})
            return payload

        def lookup(kind, identity, **kwargs):
            rows = original_lookup(kind, identity, **kwargs)
            item['requests'].append({'kind': kind, 'reference': identity, 'rows': rows})
            return rows

        with patch.object(musicbrainz, 'enrichment_details', details_read), \
                patch.object(wikidata._iao, 'genres', lookup), net.probe_errors() as errors:
            try:
                result = wikidata.probe(track)
                item['genre_tags'] = result.genre_tags
                item['observations'] = [obs.payload() for obs in result.observations]
            except Exception as error:
                item['exception'] = str(error)
            item['errors'] = [str(error) for error in errors]
        live.append(item)
        REPORT.with_name('wikidata-yield-live.json').write_text(json.dumps(live, indent=2))
        print(json.dumps({key: value for key, value in item.items() if key != 'requests'}), flush=True)


def test_mixed_saved_work_eligibility():
    """Inspect the changed genre rule against actual saved song relationships."""
    report = {}
    database = managed_database(report=report)
    if database is None:
        pytest.skip('Requires a managed private Library snapshot')
    store = Store(database)
    with closing(store.conn):
        store.init_schema()
        store.conn.execute('PRAGMA query_only=ON')
        before = store.conn.total_changes
        scope = 'WITH scope AS (' + catalog_query.LIBRARY_RECORDINGS_SQL + ') '
        tracks = [dict(row) for row in store.conn.execute(scope +
            'SELECT r.id recording_id,r.title,r.artist,r.mb_recording_id FROM scope '
            'JOIN recordings r ON r.id=scope.recording_id '
            "WHERE lower(r.title) LIKE '%mixed%' ORDER BY r.id")]
        counts, results = Counter(), []
        for track in tracks:
            if wikidata._work_title(track['title']) == track['title']:
                continue
            counts['mixed_library_recordings'] += 1
            recording = recording_mbid(track['mb_recording_id'])
            if not recording:
                counts['missing_recording_id'] += 1
                continue
            candidate, blocked = recording_relationships.genre_work(store.conn, track['recording_id'], recording)
            if blocked:
                outcome = 'blocked_saved_relationship'
            elif candidate is None:
                outcome = 'missing_saved_relationship'
            elif wikidata.eligible_work(track, candidate):
                outcome = 'eligible_core_song'
            else:
                outcome = 'other_identity_or_version_exclusion'
            counts[outcome] += 1
            results.append({'track': track, 'outcome': outcome, 'work': candidate})
        assert counts['mixed_library_recordings'] > 0
        assert store.conn.total_changes == before
    report.update(scope='catalog_query.LIBRARY_RECORDINGS_SQL', counts=dict(counts), results=results,
                  read_only_changes=0)
    report_file('wikidata-mixed-eligibility.json').write_text(json.dumps(report, indent=2))
    print(json.dumps(report['counts'], indent=2))
