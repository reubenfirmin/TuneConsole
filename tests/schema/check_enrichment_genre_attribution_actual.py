"""Trace current-run genre attribution in a private actual-library snapshot."""
import json
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone

import pytest

from tests.library_image.fixtures import managed_database, report_file
from tests.metadata_provenance_support import metadata_provenance
from yt_playlist.core.store import Store
from yt_playlist.providers import enrichment


def test_current_run_genre_attribution():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        facts = store.enrichment_reports.repository.provider_outcome_facts()
        configured = {provider['name'] for provider in enrichment.PROVIDERS}
        affected, counted, seen = [], Counter(), set()
        for track in facts['tracks'].values():
            recording = track['recording_id']
            if recording in seen or not (track['last_run'] == facts['run_id'] and
                                        track['is_refresh'] and track['genre']):
                continue
            seen.add(recording)
            source = facts['sources'].get((recording, None, 'genre'))
            entries = [entry for entry in facts['tracks'].values() if entry['recording_id'] == recording]
            overrides = [entry for entry in entries if (entry['id'], 'genre') in facts['overrides']]
            if overrides:
                latest = max(overrides, key=lambda entry: (facts['choice_order'].get(entry['id'], 0), entry['id']))
                source = facts['overrides'][latest['id'], 'genre']
            correction = next((event for event in reversed(json.loads(track['metadata_corrections']))
                               if event[2] == 'genre'), None)
            if correction is not None:
                source = (facts['sources'].get((recording, None, 'genre'))
                          if correction[4] == 'reset' else correction[3])
            counted[source or 'unattributed'] += 1
            if source in configured or source in ('user', 'manual'):
                continue
            row = dict(store.conn.execute('SELECT * FROM recordings WHERE id=?', (recording,)).fetchone())
            record = {key: json.loads(row[key]) for key in (
                'metadata_selections', 'metadata_provider_history', 'metadata_corrections', 'enrichment_run_history')}
            record.update(recording_id=recording, entry_id=track['id'], source=source, genre=track['genre'],
                          title=row['effective_title'], artist=row['effective_artist'],
                          provenance=metadata_provenance(store, track['id']),
                          providers=store.enrichment_state.enrichment_provider_state(
                              recording, include_previous=True, entry_id=track['id']))
            affected.append(record)
        def date(value):
            return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else None

        summary = [{
            'recording_id': record['recording_id'], 'title': record['title'], 'artist': record['artist'],
            'source': record['source'], 'genre': record['genre'],
            'selection': record['metadata_selections'].get('genre'),
            'genre_history': [{
                'id': event[0], 'source': event[3], 'action': event[4], 'value': event[5], 'date': date(event[7])
            } for event in record['metadata_provider_history'] if event[2] == 'genre'],
            'completed': [{'run': event[0], 'date': date(event[1]), 'refresh': event[2]}
                          for event in record['enrichment_run_history']],
            'providers': {name: {'date': date(state['at']), 'status': state['status'],
                                 'genre': state['fields'].get('genre'), 'tags': state.get('genre_tags'),
                                 'run': state.get('run_id')}
                          for name, state in record['providers'].items()},
        } for record in affected]
        report.update(run_id=facts['run_id'], source_counts=dict(counted), affected=affected)
        report_file('enrichment-genre-attribution.json').write_text(json.dumps(report, indent=2))
        report_file('enrichment-genre-attribution-summary.json').write_text(json.dumps(summary, indent=2))
        assert sum(counted.values()) == store.enrichment_reports.current_run_coverage(facts['run_id'])['genre']
        assert all(record['provenance']['fields']['genre']['value'] == record['genre'] for record in affected)
        print(json.dumps({'run_id': facts['run_id'], 'source_counts': dict(counted),
                          'affected_recordings': len(affected)}, indent=2))
