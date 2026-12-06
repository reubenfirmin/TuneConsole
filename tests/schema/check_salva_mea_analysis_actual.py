"""Observe the reported Salva Mea family without changing catalog evidence."""
from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.native_metadata_policy import source_key
from yt_playlist.repos import catalog_artist_evidence, catalog_grooming, metadata_native, recording_relationships
from yt_playlist.repos.catalog_query import enrichment_recordings_sql
from yt_playlist.util.song_versions import song_family, song_title


def test_observe_work_id_coverage_and_enrichment_history():
    report = {'actions': 'Read-only coverage and enrichment history; no provider or catalog changes',
              'observed_at': datetime.now(timezone.utc).isoformat()}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    before = path.stat()
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        scope = [dict(row) for row in conn.execute(enrichment_recordings_sql())]
        identifiers = [dict(row) for row in conn.execute(
            "SELECT recording_id,work_id,scheme,value,status,source,observed_at "
            "FROM recording_identifiers WHERE entity_type='work'")]
        links = [dict(row) for row in conn.execute(
            "SELECT l.recording_id,l.work_id,l.status,l.source,l.observed_at FROM recording_relationships l "
            f"WHERE l.kind='performance_of' AND {recording_relationships.CURRENT}")]
        accepted_work_ids = {row['work_id'] for row in identifiers if row['status'] == 'accepted'}
        accepted_references = {row['recording_id'] for row in identifiers if row['status'] == 'accepted'}
        candidate_references = {row['recording_id'] for row in identifiers if row['status'] == 'candidate'}
        accepted_links = {row['recording_id'] for row in links if row['status'] == 'accepted'}
        linked_work_ids = {row['recording_id'] for row in links
                           if row['status'] == 'accepted' and row['work_id'] in accepted_work_ids}
        enriched = {row[0] for row in conn.execute(
            "SELECT id FROM recordings WHERE enrichment_run_history<>'[]'")}
        populations = {
            'library': {row['recording_id'] for row in scope if row['in_library']},
            'discovery_only': {row['recording_id'] for row in scope
                               if row['in_discovery'] and not row['in_library']},
            'library_and_discovery': {row['recording_id'] for row in scope},
        }
        report['scope_query'] = 'repos.catalog_query.enrichment_recordings_sql; library uses in_library'
        report['coverage'] = {}
        for name, population in populations.items():
            report['coverage'][name] = {
                'recordings': len(population),
                'accepted_work_identifiers': len(population & accepted_references),
                'accepted_composition_links': len(population & accepted_links),
                'accepted_links_to_externally_identified_works': len(population & linked_work_ids),
                'pending_candidate_work_identifiers': len((population & candidate_references) - linked_work_ids),
                'completed_enrichment_at_least_once': len(population & enriched),
                'work_id_percentage': round(100 * len(population & linked_work_ids) / len(population), 4)
                                      if population else None,
            }
        report['identifier_statuses'] = [dict(row) for row in conn.execute(
            "SELECT scheme,status,count(*) rows,count(DISTINCT recording_id) recordings "
            "FROM recording_identifiers WHERE entity_type='work' GROUP BY scheme,status")]
        named = [dict(row) for row in conn.execute(
            "SELECT id,identity_key,title,artist,mb_recording_id,effective_mb_recording_id,"
            "enrichment_run_history,metadata_provider_history FROM recordings "
            "WHERE lower(title) LIKE '%salva%mea%' ORDER BY id")]
        ids = {row['id'] for row in named}
        report['named_recordings'] = named
        report['named_work_identifiers'] = [row for row in identifiers if row['recording_id'] in ids]
        report['named_work_links'] = [row for row in links if row['recording_id'] in ids]
        marks = ','.join('?' for _ in ids)
        report['named_provider_states'] = [dict(row) for row in conn.execute(
            f'SELECT * FROM enrichment_provider_state WHERE recording_id IN ({marks}) '
            'ORDER BY recording_id,provider', sorted(ids))]
        report['named_recording_identifiers'] = [dict(row) for row in conn.execute(
            f'SELECT * FROM recording_identifiers WHERE recording_id IN ({marks}) '
            'ORDER BY recording_id,id', sorted(ids))]
        references = {row['value'] for row in report['named_recording_identifiers']
                      if row['scheme'] == 'musicbrainz' and row['entity_type'] == 'recording'}
        references.update(row['mb_recording_id'] for row in named if row['mb_recording_id'])
        report['retained_provider_work_observations'] = []
        for reference in sorted(references):
            key = source_key('musicbrainz', 'recording', reference)
            source = conn.execute('SELECT revision,accepted_at FROM rec_musical_sources WHERE source_key=?',
                                  (key,)).fetchone()
            values = metadata_native.source_values(conn, key)
            report['retained_provider_work_observations'].append({
                'recording_reference': reference, 'source': dict(source) if source else None,
                'work_relations': values.get('work_relations')})
        report['work_queue'] = []
        for key, value in conn.execute('SELECT key,value FROM settings WHERE key IN (?,?)',
                                      (catalog_grooming.STATE, catalog_grooming.WORK_STATE)):
            state = json.loads(value)
            retries = state.pop('retries', {})
            ordered = sorted((deadline, int(recording)) for recording, deadline in retries.items())
            named_retries = {recording: {'retry_at': deadline, 'position_by_deadline': position}
                             for position, (deadline, recording) in enumerate(ordered, 1) if recording in ids}
            report['work_queue'].append({'key': key, 'state': state, 'retry_count': len(retries),
                'first_retry': ordered[0] if ordered else None, 'named_retries': named_retries})
        report['database_changes'] = conn.total_changes
        conn.rollback()
    after = path.stat()
    report['database_size_and_mtime_unchanged'] = (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    report_file('work-id-coverage.json').write_text(json.dumps(report, indent=2) + '\n')
    assert report['database_changes'] == 0
    assert report['database_size_and_mtime_unchanged']


def test_observe_salva_mea_inputs_and_served_versions():
    report = {'actions': 'Read-only observation; no migration, provider, worker or catalog changes',
              'observed_at': datetime.now(timezone.utc).isoformat()}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    before = path.stat()
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.create_function('groom_song_family', 1, lambda value: song_family(value or ''), deterministic=True)
        conn.execute('BEGIN')
        records = [dict(row) for row in conn.execute(
            "SELECT id,identity_key,title,artist,redirect_recording_id FROM recordings "
            "WHERE lower(title) LIKE '%salva%mea%' ORDER BY id")]
        assert records, 'The selected baseline does not contain the reported family'
        ids = [row['id'] for row in records]
        marks = ','.join('?' for _ in ids)
        scope = {row['recording_id']: dict(row) for row in conn.execute(enrichment_recordings_sql())}
        policy = recording_relationships.policy(conn)['confirmed_memberships']
        report['records'] = [row | {'scope': scope.get(row['id']),
            'selection_memberships': policy.get(row['identity_key'], [])} for row in records]
        sources = [dict(row) for row in conn.execute(
            f'SELECT * FROM track_sources WHERE recording_id IN ({marks}) ORDER BY id', ids)]
        for source in sources:
            source['normalized_song_title'] = song_title(source['orig_title'] or '')
            source['candidate_family'] = song_family(source['orig_title'] or '')
        report['sources'] = sources
        inputs, credits = catalog_grooming._official_album_track_inputs(conn, ids)
        report['matcher_inputs'] = inputs
        report['performing_credits'] = credits
        report['supported_credits'] = {row['source_id']: catalog_artist_evidence.supported_credit(row, credits)
                                      for row in inputs}
        report['song_credits'] = {row['video_id']: metadata_native.source_values(conn,
            source_key('youtube', 'item', row['video_id'])).get('song_credits') for row in inputs}
        report['proposed_groups'] = {group: {'members': sorted(members), 'evidence': evidence}
            for group, (members, evidence) in catalog_grooming._official_album_track_groups(conn, ids).items()}
        report['versions_reader'] = {row['video_id']: recording_relationships.detail(conn, row['video_id'])['group_members']
            for row in sources if row['source_type'] == 'youtube'}
        report['current_relationships'] = [dict(row) for row in conn.execute(
            f'SELECT l.* FROM recording_relationships l WHERE recording_id IN ({marks}) '
            f'AND {recording_relationships.CURRENT} ORDER BY recording_id,id', ids)]
        report['work_subjects'] = {recording: catalog_grooming._work_subject(conn, recording) for recording in ids}
        report['worker_state'] = []
        for key, value in conn.execute('SELECT key,value FROM settings WHERE key IN (?,?)',
                                      (catalog_grooming.STATE, catalog_grooming.WORK_STATE)):
            state = json.loads(value)
            retries = state.pop('retries', {})
            report['worker_state'].append({'key': key, 'state': state, 'retry_count': len(retries),
                'named_retries': {str(recording): retries[str(recording)] for recording in ids
                                 if str(recording) in retries}})
        report['database_changes'] = conn.total_changes
        conn.rollback()
    after = path.stat()
    report['database_size_and_mtime_unchanged'] = (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    report_file('salva-mea-analysis.json').write_text(json.dumps(report, indent=2) + '\n')
    assert report['database_changes'] == 0
    assert report['database_size_and_mtime_unchanged']
