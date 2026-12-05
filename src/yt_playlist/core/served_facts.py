"""Captured reporting facts; opaque diagnostics belong to keyed JSON files."""
import hashlib
from . import fao
import json
import math
from pathlib import Path
import tempfile

from .evidence_ledger import canonical
from yt_playlist.repos.served_impression_facts import FIELDS, available, references
from yt_playlist.repos.sqlite_lifecycle import database_path

RETAIN_SECONDS = 30 * 86400
MAX_BYTES = 8 * 1024 * 1024
def root_for_database(path, memory_key):
    return (Path(path).with_name(Path(path).name + '.served') if path else
            Path(tempfile.gettempdir()) / 'tuneconsole-served' / str(memory_key))


def directory(conn):
    path = database_path(conn)
    return root_for_database(path, getattr(conn, '_policy_memory_key', id(conn)))


def relative(identity):
    if type(identity) is not int or identity <= 0:
        raise ValueError('Invalid served impression identity')
    return Path(str(identity % 100).zfill(2), str(identity) + '.json')


def extract(trace):
    candidate = trace.get('candidate') or {}
    coverage = candidate.get('coverage') or {}
    experiment = trace.get('experiment') or {}
    probability = trace.get('propensity')
    if type(probability) not in (int, float) or not math.isfinite(probability):
        probability = None
    return (trace.get('policy_kind', 'live') if trace.get('policy_kind') is not None else 'live', trace.get('ranker'), candidate.get('video_id'),
            candidate.get('artist'), candidate.get('genre'), candidate.get('ownership'),
            candidate.get('last_played'), int('last_played' in candidate), int('coverage' in candidate),
            int(bool(coverage.get('genre'))), int(bool(coverage.get('year'))), int(bool(coverage.get('audio'))),
            experiment.get('comparison_id'), experiment.get('cluster'), experiment.get('cohort'),
            int(experiment.get('ranker_controlled') is True), probability,
            int((experiment.get('ppr_policy') or {}).get('algorithm') == 'unknown-legacy-cache'), int(bool(experiment)))


def reporting_trace(row):
    """Small compatibility message synthesized from typed facts, never another SQL blob."""
    candidate = {key: row[key] for key in ('video_id', 'artist', 'genre', 'ownership')}
    if row['has_last_played']:
        candidate['last_played'] = row['last_played']
    if row['has_coverage']:
        candidate['coverage'] = {axis: bool(row[axis + '_covered']) for axis in ('genre', 'year', 'audio')}
    experiment = None
    if row['has_experiment']:
        experiment = {key: row[key] for key in ('comparison_id', 'cluster', 'cohort') if row[key] is not None}
        experiment['ranker_controlled'] = bool(row['controlled'])
        if row['legacy_policy']:
            experiment['ppr_policy'] = {'algorithm': 'unknown-legacy-cache'}
    return {'policy_kind': row['policy_kind'], 'ranker': row['ranker'], 'candidate': candidate,
            'experiment': experiment, 'propensity': row['propensity']}


def _encoded(identity, at, trace):
    body = {'format': 1, 'impression_id': identity, 'served_at': at, 'provenance': trace}
    encoded = canonical({'body': body, 'sha256': hashlib.sha256(canonical(body)).hexdigest()})
    if len(encoded) > MAX_BYTES:
        raise ValueError('Served diagnostic exceeds its byte budget')
    return encoded


def diagnostic(conn, row):
    if row['diagnostic_expired']:
        return None
    path = directory(conn) / relative(row['id'])
    try:
        with fao.read(path) as stream:
            encoded = stream.read(MAX_BYTES + 1)
    except FileNotFoundError:
        raise ValueError('Unexpectedly missing served diagnostic: ' + str(row['id'])) from None
    if len(encoded) > MAX_BYTES:
        raise ValueError('Served diagnostic exceeds its byte budget')
    return _verified_diagnostic(encoded, row)


def _verified_diagnostic(encoded, row):
    document = json.loads(encoded)
    body = document.get('body') if isinstance(document, dict) else None
    if (not isinstance(body, dict) or body.get('format') != 1
            or body.get('impression_id') != row['id'] or body.get('served_at') != row['served_at']
            or hashlib.sha256(canonical(body)).hexdigest() != document.get('sha256')
            or extract(body['provenance']) != tuple(row[field] for field in FIELDS)):
        raise ValueError('Served diagnostic differs from its captured owner')
    return body['provenance']


def captured(row):
    if row['policy_kind'] is not None:
        return {key: row[key] for key in (*FIELDS, 'diagnostic_expired')}


