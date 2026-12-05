"""Capture bounded recording facts and score artist evidence off the request path."""
import json
import logging
import time
from functools import cache

from yt_playlist.core.audio_vibe_contract import INTENSITY_CHANNELS
from yt_playlist.rec import home_vibe, vibe_recording_rules as values

log = logging.getLogger(__name__)


class RecordingPreparation:
    def __init__(self, predictions, sources, genres, *, prediction, version,
                 evidence, acousticbrainz_model):
        self.predictions, self.sources, self.genres = predictions, sources, genres
        self.prediction, self.version = prediction, version
        self.evidence = evidence
        self.acousticbrainz_model = acousticbrainz_model

    def steps(self, rows, musical, *, source_inputs=None):
        input_started = time.monotonic()
        keys = [row[0] for row in rows]
        stamp = self.version()
        predictor = cache(self.prediction)
        inputs = self.predictions.inputs(keys, usable_samples=lambda samples: predictor().usable_samples(samples))
        if source_inputs is None:
            source_inputs = self.sources.recording_inputs(keys)
        decoded = [json.loads(raw) for _key, _revision, raw, _digest, _different in rows]
        labels = {features.get('genre') for payload in decoded
                  for features in (payload.get('library'), payload.get('discovered')) if features is not None}
        labels.update(value['metadata'].get('genre') for value in inputs.values() if value.get('metadata'))
        labels.update(overrides.get('genre') for _sources, overrides, _truncated in source_inputs.values())
        axes = self.genres.feature_axes(labels)
        candidates = [key for key, (sources, _overrides, _truncated) in source_inputs.items()
                      if any(source['provider'] == 'acousticbrainz' and source['scope'] == 'recording'
                             for source in sources)]
        matches = self.predictions.acousticbrainz_matches(candidates) if candidates else {}
        model = self.acousticbrainz_model() if matches else None
        tracks = values.recording_values(rows, inputs, source_inputs, axes,
                                         predictor() if any(value['samples'] for value in inputs.values()) else None, stamp,
                                         matches=matches, model=model)
        albums = self.predictions.joint_albums(keys)
        usable = {key for key, payload, _version, _digest in musical if payload is not None and tracks[key]}
        recording_ids = {key: value['recording'] for key, value in inputs.items()}
        score_started = time.monotonic()
        pooled = {}
        for vibe in (*home_vibe.PRESETS, *INTENSITY_CHANNELS):
            eligible = [key for key in usable if vibe not in tracks[key].get('acousticbrainz', {})
                        and (not tracks[key]['evidence'] or vibe not in tracks[key]['evidence']['fits'])]
            pooled[vibe] = {}
            if not eligible:
                continue
            index = self.evidence(vibe)
            pooled[vibe] = values.heuristic_values(
                index, eligible, recording_ids, tracks, albums)
            yield
        updated, resolved = values.resolved_values(musical, tracks, pooled, stamp)
        log.debug('Vibe recording batch recordings=%d input_seconds=%.6f score_seconds=%.6f measured=%d predictions=%d',
            len(keys), score_started - input_started, time.monotonic() - score_started,
            sum(bool(track and track['evidence']) for track in tracks.values()),
            sum(fit.get('source') in ('artist', 'artist_genre') for fits in resolved.values() for fit in fits.values()))
        return updated, (tracks, resolved, [])
