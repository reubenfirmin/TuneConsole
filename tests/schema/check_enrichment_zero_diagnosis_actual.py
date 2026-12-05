"""Read-only diagnosis of provider genre zeros using retained library evidence."""
from collections import Counter
from contextlib import closing
import json

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import metadata_runtime_files
from yt_playlist.core.metadata_file_contract import owner_key, revision_key
from yt_playlist.core.store import Store
from yt_playlist.repos import catalog_query


PROVIDERS = ('acousticbrainz', 'deezer')


def test_diagnose_provider_genre_zeros():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    # This private offline trace owns its connection throughout; it is not an
    # HTTP request and must not inherit the foreground reader's short deadline.
    with closing(store.conn), store._lock:
        store.init_schema()
        conn = store.conn
        # The production reader can backfill older summaries. This operates on
        # the private snapshot; record that separately from the read-only trace.
        prior = conn.total_changes
        report['chart'] = store.enrichment_reports.provider_outcomes()
        report['private_summary_backfills'] = conn.total_changes - prior
        conn.execute('PRAGMA query_only=ON')
        prior = conn.total_changes
        facts = store.enrichment_reports.repository.provider_outcome_facts()
        scope = 'WITH scope AS (' + catalog_query.LIBRARY_RECORDINGS_SQL + ') '
        report['scope'] = 'catalog_query.LIBRARY_RECORDINGS_SQL'
        report['library_recordings'] = len({row['recording_id'] for row in facts['tracks'].values()})
        descriptions = {}
        for row in conn.execute(scope + 'SELECT t.recording_id,t.id,t.title,t.artist FROM scope '
                                'JOIN catalog_tracks t ON t.recording_id=scope.recording_id ORDER BY t.id'):
            descriptions.setdefault(row['recording_id'], dict(row))
        histories = {row['recording_id']: json.loads(row['enrichment_run_history'])
                     for row in facts['tracks'].values()}
        provider_names = dict(conn.execute('SELECT metadata_provider_id,provider FROM enrichment_provider_config'))
        selections = {name: Counter() for name in PROVIDERS}
        for row in conn.execute(scope + 'SELECT r.metadata_selections FROM scope '
                                'JOIN recordings r ON r.id=scope.recording_id'):
            for field, lineage in json.loads(row[0]).items():
                provider = provider_names.get(lineage[4]) or lineage[2]
                if provider in selections:
                    selections[provider][field] += 1
        references = {}
        for row in conn.execute("SELECT owner_id,file_address,content_digest,byte_size FROM collection_file_writes "
                                "WHERE kind='runtime-metadata' AND selected=1 "
                                "AND owner_id->>0 IN ('alternatives','native')"):
            kind, owner, revision, _ = json.loads(row['owner_id'])
            references[kind, owner, revision] = tuple(row[key] for key in
                ('file_address', 'content_digest', 'byte_size'))
        root = metadata_runtime_files.directory(conn)

        def read(kind, owner, revision):
            return metadata_runtime_files.read_at(root, kind, owner, revision, missing=True,
                reference=references.get((kind, owner_key(kind, owner), revision_key(revision))))

        report['providers'] = {}
        for name in PROVIDERS:
            states = [row for row in facts['states'] if row['provider'] == name]
            result = {'states': dict(Counter(row['status'] for row in states)),
                      'selected_recording_fields': dict(selections[name]),
                      'latest_generic_matches': 0, 'current_run_generic_matches': 0,
                      'ever_genre_summary': 0, 'retained_answers': 0, 'missing_answers': 0,
                      'missing_answer_states': Counter(), 'missing_answer_examples': [],
                      'answers_with_metadata': 0, 'identifier_only_answers': 0,
                      'answer_fields': Counter(), 'answer_genres': 0, 'historical_genres': 0,
                      'examples': []}
            for state in states:
                outcomes = json.loads(state['outcomes'])
                if outcomes:
                    result['latest_generic_matches'] += bool(outcomes[-1][1])
                    result['ever_genre_summary'] += any(bool(item[2]) for item in outcomes)
                    history = histories[state['recording_id']]
                    current = ([index for index, event in enumerate(history)
                                if event[0] == facts['run_id'] and event[2] == 1]
                               if history and history[-1][0] == facts['run_id'] and history[-1][2] == 1 else [])
                    if current:
                        start = history[current[0] - 1][1] if current[0] else float('-inf')
                        checks = [item for item in outcomes if start < item[0] <= history[current[-1]][1]]
                        result['current_run_generic_matches'] += bool(checks and checks[-1][1])
                if state['status'] == 'queued' or state['provider_id'] is None:
                    continue
                body = read('alternatives', (state['recording_id'], state['provider_id']), float(state['at']))
                if body is None:
                    result['missing_answers'] += 1
                    result['missing_answer_states'][state['status']] += 1
                    if len(result['missing_answer_examples']) < 6:
                        owner = owner_key('alternatives', (state['recording_id'], state['provider_id']))
                        result['missing_answer_examples'].append({
                            'state': state, 'recording': descriptions[state['recording_id']],
                            'selected_references': [
                                {'revision': key[2], 'file': reference}
                                for key, reference in references.items()
                                if key[:2] == ('alternatives', owner)]})
                    continue
                result['retained_answers'] += 1
                fields = {key: value for key, value in body.get('fields', {}).items() if value is not None}
                metadata = {key: value for key, value in fields.items() if key != 'mb_recording_id'}
                result['answers_with_metadata'] += bool(metadata)
                result['identifier_only_answers'] += bool(fields) and not metadata
                result['answer_fields'].update(fields.keys())
                result['answer_genres'] += bool(fields.get('genre'))
                old_genres = [item for item in body.get('history', ()) if item[0] == 'genre' and item[1]]
                result['historical_genres'] += bool(old_genres)
                if fields and len(result['examples']) < 3:
                    result['examples'].append({'recording': descriptions[state['recording_id']],
                        'fields': fields, 'historical_genres': old_genres,
                        'file': references.get(('alternatives',
                            owner_key('alternatives', (state['recording_id'], state['provider_id'])),
                            revision_key(float(state['at']))))})
            native = {'sources': 0, 'missing': 0, 'scopes': Counter(), 'fields': Counter(), 'examples': []}
            sources = conn.execute(scope + 'SELECT DISTINCT s.source_key,s.revision,s.scope,s.entity_id '
                'FROM scope JOIN rec_musical_links l ON l.recording_id=scope.recording_id '
                'JOIN rec_musical_sources s ON s.source_key=l.source_key WHERE s.provider=?', (name,)).fetchall()
            for source in sources:
                body = read('native', (source['source_key'],), source['revision'])
                if body is None:
                    native['missing'] += 1
                    continue
                native['sources'] += 1
                native['scopes'][source['scope']] += 1
                native['fields'].update(body.get('observations', {}).keys())
                if len(native['examples']) < 2 and body.get('observations'):
                    native['examples'].append({'source': dict(source),
                        'fields': list(body['observations']),
                        'tags': body['observations'].get('tags')})
            result['native'] = native
            report['providers'][name] = result
        assert conn.total_changes == prior
        report['read_only_trace_changes'] = conn.total_changes - prior
        report_file('provider-genre-zero-diagnosis.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps({'scope': report['scope'], 'library_recordings': report['library_recordings'],
            'chart': [row for row in report['chart']['providers'] if row['provider'] in PROVIDERS],
            'providers': {name: {key: value for key, value in result.items() if key not in ('examples', 'native')}
                          for name, result in report['providers'].items()}}, indent=2))
