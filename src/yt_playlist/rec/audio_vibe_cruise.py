"""Frozen Cruise suitability, composed with five other vibe specialists.

It reads bundled coefficients, never annotations or experiment files.
Individual suitability ranks recordings within this purpose; the independent
specialists do not select an overall six-way winner.
"""
import base64
import binascii
import hashlib
import json
from pathlib import Path
from statistics import mean, median
import zlib

from yt_playlist.core import audio_embedding
from yt_playlist.core.audio_vibe_contract import TAXONOMY_VERSION
from yt_playlist.core.audio_model_files import artifact_loader
from yt_playlist.rec import audio_vibe_runtime as bounded

FORMAT = 'audio-vibe-cruise-1'
MAX_BYTES = 256 * 1024
MAX_PAYLOAD = 1024 * 1024
MAX_EXCERPTS = bounded.MAX_EXCERPTS
SOURCES = ('pmemo', 'deam')
VERSION = 'cruise-routing-2'
DEFAULT_PATH = Path(__file__).with_name('data') / 'cruise-vibes.json'
ENVIRONMENT_KEY = 'YT_PLAYLIST_AUDIO_VIBE_CRUISE_MODEL'
MODE_KEY = 'YT_PLAYLIST_AUDIO_VIBE_CRUISE_MODE'


def configured_path():
    return bounded.configured(ENVIRONMENT_KEY, str(DEFAULT_PATH)) or None


def mode():
    value = bounded.configured(MODE_KEY, 'active')
    return value if value in ('active', 'shadow', 'off') else 'off'


def identity():
    """Include routing policy and mode in bounded background invalidation."""
    return bounded.identity(VERSION, mode(), configured_path(), load)


def _unpack(artifact):
    if (not isinstance(artifact, dict) or artifact.get('format') != FORMAT
            or artifact.get('taxonomy_version') != TAXONOMY_VERSION
            or artifact.get('feature_names') != list(audio_embedding.FEATURES)
            or artifact.get('feature_version') != audio_embedding.VERSION
            or not bounded.valid_hash(artifact.get('embedding_signature'))
            or not bounded.valid_hash(artifact.get('source_plan_sha256'))
            or artifact.get('aggregation') != 'mean_native_then_map'
            or artifact.get('combination') != 'equal_pmemo_deam'
            or artifact.get('score_semantics') != 'independent_uncalibrated_suitability'
            or artifact.get('encoding') != 'zlib-json-base64'
            or not bounded.valid_hash(artifact.get('payload_sha256'))
            or not isinstance(artifact.get('payload'), str)):
        raise ValueError('Incompatible Cruise artifact')
    try:
        compressed = base64.b64decode(artifact['payload'], validate=True)
        decoder = zlib.decompressobj()
        raw = decoder.decompress(compressed, MAX_PAYLOAD + 1)
        if (len(raw) > MAX_PAYLOAD or not decoder.eof or decoder.unused_data
                or decoder.unconsumed_tail):
            raise ValueError('Cruise payload exceeds bounds or has trailing data')
        if hashlib.sha256(raw).hexdigest() != artifact['payload_sha256']:
            raise ValueError('Cruise payload checksum differs')
        payload = json.loads(raw)
    except (binascii.Error, zlib.error, UnicodeError, RecursionError) as error:
        raise ValueError('Invalid Cruise payload') from error
    if not isinstance(payload, dict) or set(payload) != set(SOURCES):
        raise ValueError('Cruise requires both frozen sources')
    for source in SOURCES:
        expert = payload[source]
        if (not isinstance(expert, dict) or expert.get('source') != source
                or expert.get('target_names') not in (['arousal', 'valence'], ['valence', 'arousal'])
                or not bounded.valid_hash(expert.get('source_expert_sha256'))):
            raise ValueError('Invalid Cruise source identity')
        bounded.validate_stage(expert.get('model'), audio_embedding.DIMENSIONS, 2)
    return {'header': artifact, 'experts': payload}


load = artifact_loader(_unpack, MAX_BYTES, exact_size=False)


def score(model, values):
    values = bounded.chunks(values)
    native, scores = {}, {}
    for source in SOURCES:
        expert = model['experts'][source]
        predicted = [bounded.predict(expert['model'], row) for row in values]
        targets = dict(zip(expert['target_names'], zip(*predicted, strict=True), strict=True))
        native[source] = {name: mean(observations) for name, observations in targets.items()}
        # Give gentle movement and positive affect the same zero-to-one range.
        # The two movement terms meet at arousal 1/3, with a peak of 2/3.
        scores[source] = [(1.5 * min(2 * arousal, 1 - arousal) + valence) / 2
                          for arousal, valence in zip(targets['arousal'], targets['valence'], strict=True)]
    return {'score': median(mean(pair) for pair in zip(*scores.values(), strict=True)),
            'source_scores': {source: median(observations) for source, observations in scores.items()},
            'native': native, 'sample_count': len(values),
            'aggregation': 'middle_excerpt', 'sha256': model['sha256'],
            'score_semantics': 'independent_uncalibrated_suitability'}


def apply(samples, prediction):
    """Add selected-vibe suitability after successful shared-model inference.

    The shared ranking, threshold, top label and intensity inputs stay on their
    original scale. Only recommendation preparation consumes suitability.
    Optional-model failures preserve the complete shared prediction.
    """
    return bounded.apply(samples, prediction, selected_mode=mode(), path=configured_path(),
                         loader=load, scorer=score, vibe='cruise')
