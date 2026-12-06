"""Read the installed Vibe version storage and evidence without changing it."""
from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import vibe_provenance
from yt_playlist.repos import recording_library


def test_observe_vibe_version_storage_and_lineage():
    report = {'observed_at': datetime.now(timezone.utc).isoformat(),
              'actions': 'Read-only Vibe storage, shared scope and retained evidence; no workers or provider calls'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    before = path.stat()
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')

        def rows(sql, parameters=()):
            return [dict(row) for row in conn.execute(sql, parameters)]

        report['registry'] = rows('''
            SELECT COUNT(*) entries,MIN(LENGTH(value)) shortest,
                   MAX(LENGTH(value)) longest,AVG(LENGTH(value)) average,
                   SUM(LENGTH(value)) text_characters FROM vibe_versions
        ''')[0]
        report['longest_versions'] = rows('''
            SELECT id,LENGTH(value) characters,value FROM vibe_versions
            ORDER BY LENGTH(value) DESC,id LIMIT 3
        ''')
        report['measurement_version_families'] = rows('''
            SELECT m.source,m.model_version_id,v.value,COUNT(*) measurements
            FROM measurements m JOIN vibe_versions v ON v.id=m.model_version_id
            GROUP BY m.source,m.model_version_id ORDER BY m.source,m.model_version_id
        ''')
        report['stored_rows'] = rows('''
            SELECT 'measurements' kind,source,COUNT(*) rows FROM measurements GROUP BY source
            UNION ALL SELECT 'predictions',kind,COUNT(*) FROM predictions GROUP BY kind
            UNION ALL SELECT 'recording_vibes',source,COUNT(*) FROM recording_vibes GROUP BY source
        ''')
        scope = f'WITH population AS ({recording_library.ENRICHMENT_SQL}) '
        report['population_query'] = 'recording_library.ENRICHMENT_SQL (Library plus Discovery)'
        report['population'] = rows(scope + '''
            SELECT COUNT(*) recordings,SUM(in_library) library,SUM(in_discovery) discovery FROM population
        ''')[0]
        report['served_scores_in_population'] = rows(scope + '''
            SELECT v.source,COUNT(*) scores,COUNT(DISTINCT v.recording_id) recordings
            FROM served_vibe_fits v JOIN population p USING(recording_id) GROUP BY v.source
        ''')
        report['original_evidence'] = rows('''
            SELECT m.source,COUNT(*) measurements,
                   SUM(EXISTS(SELECT 1 FROM measurement_samples s WHERE s.measurement_id=m.id)) with_samples,
                   SUM(m.used_by_model) retained_for_models
            FROM measurements m GROUP BY m.source
        ''')
        report['repeated_input_versions'] = rows('''
            SELECT COUNT(*) groups,SUM(n) measurements FROM (
                SELECT COUNT(*) n FROM measurements
                GROUP BY recording_id,vibe,input_digest HAVING COUNT(DISTINCT model_version_id)>1)
        ''')[0]
        report['current_prediction_evidence'] = rows('''
            SELECT p.provenance_state,COUNT(*) fits,SUM(p.model_generation IS NOT NULL) with_shared_model
            FROM recording_vibes v JOIN predictions p ON p.id=v.prediction_id
            GROUP BY p.provenance_state
        ''')
        example_sql = '''
            SELECT v.*,r.title,r.artist,p.provenance_state,HEX(p.model_generation) model_generation
            FROM vibe_recording_fits v JOIN recordings r ON r.id=v.recording_id
            LEFT JOIN predictions p ON p.id=v.prediction_id
        '''
        report['owner_example_matches'] = rows(example_sql + '''
            WHERE v.source='artist' AND v.recordings=6 AND ABS(v.score-?)<1e-14
            AND ABS(v.support-?)<1e-14 ORDER BY v.recording_id,v.vibe LIMIT 10
        ''', (0.5113273981155638, 0.6581196581196581))
        examples = report['owner_example_matches'] or rows(example_sql + '''
            WHERE v.source='artist' AND v.recordings=6 AND p.provenance_state='ready'
            ORDER BY v.recording_id,v.vibe LIMIT 2
        ''')
        report['artist_examples'] = []
        for example in examples[:2]:
            evidence = vibe_provenance.read(conn, example['prediction_id'])
            item = {'fit': example, 'receipt': evidence}
            if evidence and evidence['inputs']:
                identities = evidence['inputs']
                slots = ','.join('?' for _ in identities)
                item['originals'] = rows(f'''
                    SELECT m.id,m.recording_id,m.vibe,m.score,m.support,m.source,m.input_digest,
                           r.title,r.artist,v.value model_version,
                           (SELECT COUNT(*) FROM measurement_samples s WHERE s.measurement_id=m.id) samples
                    FROM measurements m JOIN recordings r ON r.id=m.recording_id
                    JOIN vibe_versions v ON v.id=m.model_version_id
                    WHERE m.id IN ({slots}) ORDER BY m.id
                ''', identities)
            report['artist_examples'].append(item)
        report['database_changes'] = conn.total_changes
        conn.rollback()
    after = path.stat()
    report['database_size_and_mtime_unchanged'] = (
        after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    report_file('2179-vibe-version-analysis.json').write_text(json.dumps(report, indent=2, default=str))
    assert report['database_changes'] == 0
    assert report['database_size_and_mtime_unchanged']
