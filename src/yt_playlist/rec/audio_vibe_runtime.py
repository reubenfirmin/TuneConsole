"""Neutral, bounded inference helpers for frozen audio-vibe specialists.

Specialists own their artifact contracts, native targets and aggregation policy.
This module owns bounded loading, validation, coefficient arithmetic and optional-model isolation.
It never loads annotations, research modules or network resources.
"""
from dataclasses import dataclass
import math
import os
from pathlib import Path
from statistics import mean

from yt_playlist.core import audio_embedding
from yt_playlist.core.audio_vibe_contract import TAXONOMY_VERSION
from yt_playlist.core.audio_model_files import AudioModelFiles, artifact_loader
from yt_playlist.rec import audio_vibe_arc

MAX_EXCERPTS = 128
MODEL_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError)


def configured(name, default):
    return AudioModelFiles(os.environ).configured(name, default)


def valid_hash(value):
    return isinstance(value, str) and len(value) == 64 and all(c in '0123456789abcdef' for c in value)


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def vector(values, size, positive=False):
    return (isinstance(values, list) and len(values) == size
            and all(finite(v) and (not positive or v > 0) for v in values))


def matrix(values, rows, columns):
    return isinstance(values, list) and len(values) == rows and all(vector(row, columns) for row in values)


def validate_stage(model, inputs, outputs, *, allow_rff=True):
    if not isinstance(model, dict) or any(not vector(model.get(key), inputs, key == 'scale')
                                        for key in ('medians', 'mean', 'scale')):
        raise ValueError('Invalid audio-vibe preprocessing')
    kind = model.get('kind')
    if kind == 'ridge':
        if not matrix(model.get('weights'), inputs, outputs) or not vector(model.get('intercept'), outputs):
            raise ValueError('Invalid audio-vibe ridge coefficients')
    elif kind == 'rff' and allow_rff:
        width = model.get('features')
        if (type(width) is not int or not 1 <= width <= 128
                or not matrix(model.get('frequencies'), inputs, width)
                or not vector(model.get('offsets'), width)
                or not isinstance(model.get('linear'), dict)):
            raise ValueError('Invalid audio-vibe random features')
        validate_stage({'kind': 'ridge', **model.get('linear', {})}, width, outputs, allow_rff=False)
    else:
        raise ValueError('Unsupported audio-vibe learner')


def validate_header(artifact, expected, *, label,
                    hash_keys=('embedding_signature', 'source_model_sha256', 'source_plan_sha256')):
    """Validate common envelope fields shared across frozen audio-vibe specialists."""
    if (not isinstance(artifact, dict)
            or any(artifact.get(key) != value for key, value in expected.items())
            or artifact.get('taxonomy_version') != TAXONOMY_VERSION
            or artifact.get('feature_version') != audio_embedding.VERSION
            or artifact.get('feature_names') != list(audio_embedding.FEATURES)
            or artifact.get('score_semantics') != 'independent_uncalibrated_suitability'
            or any(not valid_hash(artifact.get(key)) for key in hash_keys)):
        raise ValueError(f'Incompatible {label}')
    return artifact


def validate_consensus(artifact, expected, targets):
    """Validate a source-native ridge consensus against its specialist's explicit header."""
    label = expected['vibe'].capitalize()
    validate_header(artifact, expected, label=f'{label} model')
    if not isinstance(artifact.get('experts'), dict) or set(artifact['experts']) != set(targets):
        raise ValueError(f'Incompatible {label} model')
    for source, names in targets.items():
        expert = artifact['experts'][source]
        if (not isinstance(expert, dict) or expert.get('target_names') != names
                or type(expert.get('training_rows')) is not int or expert['training_rows'] <= 0):
            raise ValueError(f'Invalid {label} source identity')
        validate_stage(expert.get('model'), audio_embedding.DIMENSIONS, len(names), allow_rff=False)
    return artifact


def score_result(score, *, native, sample_count, aggregation, sha256, source_scores=None):
    """Build the canonical independent suitability payload shared by all vibe specialists."""
    result = {
        'score': score,
        'native': native,
        'sample_count': sample_count,
        'aggregation': aggregation,
        'sha256': sha256,
        'score_semantics': 'independent_uncalibrated_suitability',
    }
    if source_scores is not None:
        result['source_scores'] = source_scores
    return result


def score_consensus(model, values, *, targets, weights, aggregation, source_map=None):
    """Score a source-native consensus specialist and aggregate its weighted source scores."""
    values = chunks(values)
    native, scores = {}, {}
    for source, target_names in targets.items():
        expert = model['header']['experts'][source]
        attributes = native_attributes(expert['model'], target_names, values)
        native[source] = attributes
        scores[source] = mean(attributes.values()) if source_map is None else source_map(source, attributes)
    return score_result(
        sum(scores[source] * weight for source, weight in weights.items()),
        native=native,
        source_scores=scores,
        sample_count=len(values),
        aggregation=aggregation,
        sha256=model['sha256'],
    )


@dataclass(frozen=True)
class VibeSpecialistSpec:
    """Declarative runtime contract shared by frozen audio-vibe specialist modules."""

    vibe: str
    format: str
    default_path: Path
    environment_key: str
    mode_key: str
    max_bytes: int
    allowed_modes: tuple[str, ...] = ('active', 'off')

    def configured_path(self):
        return configured(self.environment_key, str(self.default_path)) or None

    def mode(self):
        value = configured(self.mode_key, 'active')
        return value if value in self.allowed_modes else 'off'

    def apply(self, samples, prediction, *, loader, scorer, selected_mode=None, path=None):
        return apply(
            samples, prediction,
            selected_mode=self.mode() if selected_mode is None else selected_mode,
            path=self.configured_path() if path is None else path,
            loader=loader, scorer=scorer, vibe=self.vibe,
        )


def read_artifact(path, size, max_bytes, unpack, *, exact_size=True):
    """Read logical FAO bytes; callers retain their own two-entry identity cache.

    Cruise historically permits a size change within its byte bound. Other
    specialists require a positive size and an exact-length read.
    """
    model, digest = AudioModelFiles(os.environ).load(path, size, max_bytes, unpack, exact_size=exact_size)
    model['sha256'] = digest
    return model


def consensus_loader(validate, max_bytes):
    """Give one specialist its own two-entry cache keyed by physical file identity."""
    return artifact_loader(lambda artifact: {'header': validate(artifact)}, max_bytes)


def predict(model, values):
    normalized = [(v - center) / scale for v, center, scale in
                  zip(values, model['mean'], model['scale'], strict=True)]
    if not all(finite(v) for v in normalized):
        raise ValueError('Nonfinite audio-vibe normalized input')
    if model['kind'] == 'rff':
        width = model['features']
        projected = [math.cos(offset + math.sumprod(column, normalized)) * math.sqrt(2 / width)
                     for offset, column in zip(model['offsets'], zip(*model['frequencies'], strict=True), strict=True)]
        return predict({'kind': 'ridge', **model['linear']}, projected)
    result = [intercept + math.sumprod(column, normalized)
              for intercept, column in zip(model['intercept'], zip(*model['weights'], strict=True), strict=True)]
    if not all(finite(v) for v in result):
        raise ValueError('Nonfinite audio-vibe native output')
    return [max(0., min(1., value)) for value in result]


def native_attributes(model, targets, values):
    """Predict and clip each excerpt before averaging each source-native target."""
    predicted = [predict(model, row) for row in values]
    return dict(zip(targets, (mean(column) for column in zip(*predicted, strict=True)), strict=True))


def chunks(values):
    if (not isinstance(values, (list, tuple)) or not 1 <= len(values) <= MAX_EXCERPTS
            or not all(vector(row, audio_embedding.DIMENSIONS) and all(abs(v) <= 1e6 for v in row)
                       for row in values)):
        raise ValueError('Invalid audio-vibe excerpt embeddings')
    return values


def apply(samples, prediction, *, selected_mode, path, loader, scorer, vibe):
    """Merge one eligible specialist without disturbing earlier specialists."""
    if selected_mode == 'off' or not path:
        return prediction
    try:
        model = loader(path)
        return apply_loaded(samples, prediction, selected_mode=selected_mode, model=model, scorer=scorer, vibe=vibe)
    except MODEL_ERRORS:
        return prediction


def apply_loaded(samples, prediction, *, selected_mode, model, scorer, vibe):
    """Pure specialist merge with an already loaded and validated artifact."""
    if selected_mode == 'off':
        return prediction
    try:
        if {audio_embedding.signature(sample) for sample in samples} != {model['header']['embedding_signature']}:
            return prediction
        chunks([sample['embedding']['values'] for sample in samples])
        candidate = audio_vibe_arc.specialist(samples, model, scorer, vibe)
    except MODEL_ERRORS:
        return prediction
    suitability = dict(prediction.get('suitability', {}))
    if selected_mode == 'active':
        suitability[vibe] = candidate['score']
    return {**prediction, 'suitability': suitability,
            'individual_models': {**prediction.get('individual_models', {}),
                                  vibe: {**candidate, 'mode': selected_mode}}}
