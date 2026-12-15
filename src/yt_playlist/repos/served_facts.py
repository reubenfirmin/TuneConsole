"""Captured reporting facts; opaque diagnostics belong to keyed JSON files."""
import hashlib
from yt_playlist.core import fao, file_paths
import json
import math
from pathlib import Path

from yt_playlist.core.evidence_ledger import canonical
from yt_playlist.repos.served_impression_facts import FIELDS

RETAIN_SECONDS = 30 * 86400
MAX_BYTES = 8 * 1024 * 1024


def root_for_database(path, memory_key):
    return file_paths.root_for_database(path, memory_key, 'served')


def directory(conn):
    return file_paths.directory(conn, 'served')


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
    kind = trace.get('policy_kind')
    return ('live' if kind is None else kind, trace.get('ranker'), candidate.get('video_id'),
            candidate.get('artist'), candidate.get('genre'), candidate.get('ownership'),
            candidate.get('last_played'), int('last_played' in candidate), int('coverage' in candidate),
            int(bool(coverage.get('genre'))), int(bool(coverage.get('year'))), int(bool(coverage.get('audio'))),
            experiment.get('comparison_id'), experiment.get('cluster'), experiment.get('cohort'),
            int(experiment.get('ranker_controlled') is True), probability,
            int((experiment.get('ppr_policy') or {}).get('algorithm') == 'unknown-legacy-cache'), int(bool(experiment)))


def reporting_trace(row):
    """Project captured reporting fields without opening a diagnostic file."""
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


def _sql_trace(trace):
    (policy_kind, ranker, video_id, artist, genre, ownership, last_played,
     has_last_played, has_coverage, genre_cov, year_cov, audio_cov,
     comp_id, cluster, cohort, controlled, propensity, legacy_policy, has_experiment) = extract(trace)
    candidate = {'video_id': video_id, 'artist': artist, 'genre': genre, 'ownership': ownership}
    if has_last_played:
        candidate['last_played'] = last_played
    if has_coverage:
        candidate['coverage'] = {'genre': bool(genre_cov), 'year': bool(year_cov), 'audio': bool(audio_cov)}
    experiment = None
    if has_experiment:
        experiment = {k: v for k, v in (('comparison_id', comp_id), ('cluster', cluster), ('cohort', cohort)) if v is not None}
        experiment['ranker_controlled'] = bool(controlled)
        if legacy_policy:
            experiment['ppr_policy'] = {'algorithm': 'unknown-legacy-cache'}
    return {'policy_kind': policy_kind, 'ranker': ranker, 'candidate': candidate,
            'experiment': experiment, 'propensity': propensity}


def _encoded(identity, at, trace):
    base = _sql_trace(trace)
    extra = {}
    omit_nested = {}
    for key, value in trace.items():
        if key == 'candidate' and isinstance(value, dict):
            diff = {ck: cv for ck, cv in value.items() if ck not in base['candidate'] or base['candidate'][ck] != cv}
            if diff:
                extra['candidate'] = diff
            missing = [ck for ck in base['candidate'] if ck not in value]
            if missing:
                omit_nested['candidate'] = missing
        elif key == 'experiment' and isinstance(value, dict):
            base_exp = base.get('experiment')
            if base_exp is None:
                extra['experiment'] = value
            else:
                diff = {ek: ev for ek, ev in value.items() if ek not in base_exp or base_exp[ek] != ev}
                if diff:
                    extra['experiment'] = diff
                missing = [ek for ek in base_exp if ek not in value]
                if missing:
                    omit_nested['experiment'] = missing
        elif key not in base or base[key] != value:
            extra[key] = value
    payload = {'format': 2, 'id': identity, 'at': at, 'extra': extra}
    omit = [key for key in base if key not in trace]
    if omit:
        payload['omit'] = omit
    if omit_nested:
        payload['omit_nested'] = omit_nested
    encoded = canonical(payload)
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
    except fao.CorruptFile:
        raise ValueError('Served diagnostic differs from its captured owner') from None
    if len(encoded) > MAX_BYTES:
        raise ValueError('Served diagnostic exceeds its byte budget')
    return _verified_diagnostic(encoded, row)


def _verified_diagnostic(encoded, row):
    document = json.loads(encoded)
    if isinstance(document, dict) and document.get('format') == 2:
        extra = document.get('extra')
        if (document.get('id') != row['id'] or document.get('at') != row['served_at']
                or not isinstance(extra, dict)):
            raise ValueError('Served diagnostic differs from its captured owner')
        provenance = reporting_trace(row)
        for key in document.get('omit', ()):
            provenance.pop(key, None)
        for parent, keys in (document.get('omit_nested') or {}).items():
            if isinstance(provenance.get(parent), dict):
                provenance[parent] = {k: v for k, v in provenance[parent].items() if k not in keys}
        for key, value in extra.items():
            if key in ('candidate', 'experiment') and isinstance(value, dict) and isinstance(provenance.get(key), dict):
                provenance[key] = {**provenance[key], **value}
            else:
                provenance[key] = value
        if extract(provenance) != tuple(row[field] for field in FIELDS):
            raise ValueError('Served diagnostic differs from its captured owner')
        return provenance
    # XXX: legacy served diagnostic v1 {body, sha256} envelope reader (#2629)
    body = document.get('body') if isinstance(document, dict) else None
    if (not isinstance(body, dict) or body.get('format') != 1
            or body.get('impression_id') != row['id'] or body.get('served_at') != row['served_at']
            or hashlib.sha256(canonical(body)).hexdigest() != document.get('sha256')
            or extract(body['provenance']) != tuple(row[field] for field in FIELDS)):
        raise ValueError('Served diagnostic differs from its captured owner')
    return body['provenance']


def captured(row):
    return {key: row[key] for key in (*FIELDS, 'diagnostic_expired')}


