"""Prediction reuse, contributor admission and publication plans without I/O."""
from dataclasses import dataclass, field
import hashlib
import json

from . import fao
from .audio_vibe_contract import ACOUSTICBRAINZ_ESTIMATE, POOLED_SOURCES
from .evidence_ledger import canonical

PUBLICATION_COLUMNS = ('recording_id', 'vibe', 'score', 'support', 'source', 'measurement_id',
                       'prediction_id', 'artist_key', 'subgenre_key',
                       'recordings', 'variance')


def _same_publication(old, values):
    return (old is not None and old.get('inputs_version_id') is None
            and all(old[name] == value for name, value in zip(PUBLICATION_COLUMNS, values)))


@dataclass
class PreparedVibes:
    measurements: list
    samples: list
    predictions: list
    publications: list
    deleted: list
    cohorts: set
    provenance: list = field(default_factory=list)
    staged: list = field(default_factory=list)
    markers: list = field(default_factory=list)
    roots: list = field(default_factory=list)
    file_records: list = field(default_factory=list)
    classifier_inputs: list = field(default_factory=list)
    deleted_inputs: list = field(default_factory=list)
    estimates: list = field(default_factory=list)
    deleted_estimates: list = field(default_factory=list)
    measurement_labels: set = field(default_factory=set)
    prediction_labels: set = field(default_factory=set)

    def close(self):
        for publication in self.staged:
            publication.close()


def _same_inputs(facts, pid, inputs):
    saved = facts.get(pid)
    if saved is None:
        return False
    fingerprint, state, _generation = saved
    if state != 'ready':
        raise fao.CorruptFile('Current calculation provenance expired while referenced')
    return fingerprint == hashlib.sha256(canonical(sorted(inputs))).digest()


def prepare(tracks, resolved, touched, now, facts, genre_axes):
    ids, previous_rows = facts['ids'], facts['previous']
    next_mid, next_pid = facts['next_measurement'], facts['next_prediction']
    measurements, samples, mids, originals = [], [], {}, dict(facts['originals'])
    for key, track in tracks.items():
        if key not in ids or not track or not track['evidence']:
            continue
        evidence, rid = track['evidence'], ids[key]
        for vibe, fit in evidence['fits'].items():
            row = facts['measurements'].get((rid, vibe, fit['score'], fit['support'], evidence['source']))
            if row:
                mid = row[0]
                if tuple(row[1:]) != (fit['score'], fit['support'], evidence['source']):
                    raise ValueError('Original measurement identity changed its score')
            else:
                mid, next_mid = next_mid, next_mid + 1
                measurements.append((mid, rid, vibe, fit['score'], fit['support'], evidence['source'],
                                     evidence['input_digest'], now))
            originals[mid] = vibe, rid
            mids[key, vibe] = mid
            samples.extend((mid, sid) for sid in evidence.get('sample_ids', []))
    plan = PreparedVibes(measurements, samples, [], [], [], set(touched))
    plan.measurement_labels.update(mids.values())
    for key, track in tracks.items():
        rid = ids.get(key)
        if rid is None:
            continue
        previous = previous_rows.get(rid, {})
        previous_input = facts.get('classifier_inputs', {}).get(rid)
        previous_estimates = facts.get('estimates', {}).get(rid, {})
        classifier_input = track.get('acousticbrainz_input') if track else None
        if classifier_input != previous_input:
            if classifier_input is None:
                if not any(isinstance(value, list) for value in previous_estimates.values()):
                    plan.deleted_inputs.append((rid,))
            else:
                plan.classifier_inputs.append((rid, *classifier_input))
        fits = resolved.get(key, {})
        preserved = {vibe for vibe, old in previous.items() if old.get('retired_label') and (
            vibe not in fits or old['source'] == 'audio_measurement' and (
                not track or not track['evidence'] or vibe not in track['evidence']['fits']))}
        estimate_vibes = {vibe for vibe, fit in fits.items() if fit['source'] == ACOUSTICBRAINZ_ESTIMATE}
        plan.deleted.extend((rid, vibe) for vibe in
                            (previous.keys() & estimate_vibes | (previous.keys() - fits.keys())) - preserved)
        estimates = track.get('acousticbrainz', {}) if track else {}
        plan.deleted_estimates.extend((rid, vibe) for vibe in previous_estimates.keys() - estimates.keys()
                                      if not isinstance(previous_estimates[vibe], list))
        for vibe, fit in estimates.items():
            estimate = fit['score']
            prior = previous_estimates.get(vibe)
            if classifier_input != previous_input or prior != estimate:
                plan.estimates.append((rid, vibe, estimate))
        if track is None:
            continue
        if track['genre'] and genre_axes.get(track['genre'], (None, None))[1] != track['genre']:
            raise ValueError('Prediction conditioning requires a canonical specific genre key')
        for vibe, fit in fits.items():
            if vibe in preserved:
                continue
            source, mid, pid = fit['source'], mids.get((key, vibe)), None
            if source == ACOUSTICBRAINZ_ESTIMATE:
                continue
            if source in POOLED_SOURCES:
                old = previous.get(vibe)
                inputs = {mids.get((identity, vibe), original) for identity, original in fit['inputs'].items()}
                if not inputs or None in inputs:
                    raise ValueError('A prediction requires original measurement inputs')
                if (old and old['prediction_id'] is not None and old['source'] == source
                        and old['score'] == fit['score'] and old['support'] == fit['support']
                        and old['artist_key'] == track['artist']
                        and old['subgenre_key'] == track['genre']
                        and _same_inputs(facts['provenance'], old['prediction_id'], inputs)):
                    pid = old['prediction_id']
                if pid is None:
                    subjects = set()
                    for original in inputs:
                        subject = originals.get(original)
                        if not subject or subject[0] != vibe or subject[1] == rid or subject[1] in subjects:
                            raise ValueError('Prediction inputs require distinct original recordings of the same vibe')
                        subjects.add(subject[1])
                    artists = json.loads(track['artist'] or '[]') if source != 'genre' else []
                    if source != 'genre' and not artists:
                        raise ValueError('Complete calculation requires original artist conditioning')
                    if any(artist not in facts['artists'] for artist in artists):
                        raise ValueError('Unknown conditioning artist')
                    pid, next_pid = next_pid, next_pid + 1
                    plan.predictions.append((pid, rid, vibe, fit['score'], fit['support'],
                        track['genre'] if source != 'artist' else None, source, now))
                    plan.provenance.append((pid, inputs, artists))
                mid = None
                plan.prediction_labels.add(pid)
            values = (rid, vibe, fit['score'], fit['support'], source, mid, pid,
                      track['artist'], track['genre'], fit.get('recordings'), fit.get('variance'))
            if not _same_publication(previous.get(vibe), values):
                plan.publications.append(values)
    return plan


def current(rows, sample_ids):
    if not rows:
        return None
    own = [row for row in rows if row['measurement_id'] is not None]
    evidence = None
    if own:
        evidence = {'source': own[0]['source'], 'input_digest': own[0]['input_digest'],
                    'sample_ids': sorted(set(sample_ids)),
                    'fits': {row['vibe']: {'score': row['score'], 'support': row['support']} for row in own}}
    return {'artist': rows[0]['artist_key'], 'genre': rows[0]['subgenre_key'], 'evidence': evidence}


def add_cohort(stats, inputs, rows):
    for identity, mid, vibe, score, support in rows:
        inputs.setdefault(vibe, {})[identity] = mid
        values = stats.setdefault(vibe, [0, 0., 0., 0.])
        weighted = support * score
        values[0] += 1
        values[1] += support
        values[2] += weighted
        values[3] += weighted * score
