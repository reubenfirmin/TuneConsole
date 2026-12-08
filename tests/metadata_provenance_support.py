"""Inspect compact metadata choices independently of the reporting API."""
import json

from yt_playlist.repos import metadata_writes as metadata
from yt_playlist.repos import catalog_writes as catalog
from yt_playlist.repos import metadata_runtime_files
from yt_playlist.repos import metadata_runtime


def provider_result(store, entry, provider, fields, *, now=1, run_id='run'):
    subject = store.tracks.catalog_subject(entry)
    store.enrichment_state.record_enrichment_attempt(subject['identity_key'], provider, fields,
        video_id=subject['video_id'], now=now, run_id=run_id)


def metadata_provenance(store, entry):
    with store._lock:
        conn = store.conn
        track = conn.execute('SELECT * FROM catalog_tracks WHERE id=?', (entry,)).fetchone()
        assert track is not None
        choices = {metadata_runtime.FIELDS[row['field']-1]: row for row in conn.execute(
            'SELECT * FROM current_runtime_choices WHERE entry_id=?', (entry,))}
        decisions = []
        for field, choice in choices.items():
            for revision in range(1, choice['revision']+1):
                document = metadata_runtime_files.read(conn, 'choices', (choice['id'],), revision)
                decisions.append({'id': choice['id'], 'entry_id': entry, 'field': field,
                    'value_json': json.dumps(document['value']), 'source': document['source'],
                    'chosen_at': document['at'], 'withdrawn': document['withdrawn']})
        fields = {}
        for field in (*catalog.ITEM_FIELDS, *catalog.RECORDING_FIELDS):
            choice = choices.get(field)
            override = bool(choice and choice['kind'] != 0)
            source = None
            if override:
                source = conn.execute('SELECT provider FROM enrichment_provider_config WHERE metadata_provider_id=?',
                                      (choice['provider_id'],)).fetchone()[0]
            fields[field] = {'value': track[field], 'override': override,
                'source': source or metadata.selected_source(conn, entry, field)
                or ('missing' if track[field] is None else 'unknown')}
        return {'fields': fields, 'decisions': sorted(decisions, key=lambda d: (
            d['chosen_at'] is not None, d['chosen_at'] if d['chosen_at'] is not None else 0, d['id']))}
