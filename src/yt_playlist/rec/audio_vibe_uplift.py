"""PMEmo valence for independent Uplift suitability.

The broader positivity consensus weakened listening-purpose ordering and the
catalog forecasts trained on it. Keep the selected native head independent of
listener feedback at runtime; saved judgments evaluate the offline mapping.
"""
from pathlib import Path
from statistics import mean

from yt_playlist.rec import audio_vibe_runtime as bounded

FORMAT = 'audio-vibe-uplift-1'
VERSION = 'uplift-routing-2'
MAX_BYTES = 256 * 1024
DEFAULT_PATH = Path(__file__).with_name('data') / 'uplift-vibes.json'
ENVIRONMENT_KEY = 'YT_PLAYLIST_AUDIO_VIBE_UPLIFT_MODEL'
MODE_KEY = 'YT_PLAYLIST_AUDIO_VIBE_UPLIFT_MODE'
TARGETS = {'pmemo': ['valence']}
WEIGHTS = {'pmemo': 1.}
AGGREGATION = 'mean_clipped_native_then_fixed_map'
TRAINING_AGGREGATION = 'mean_embedding_per_annotated_recording'


def configured_path():
    return bounded.configured(ENVIRONMENT_KEY, str(DEFAULT_PATH)) or None


def mode():
    return 'active' if bounded.configured(MODE_KEY, 'active') == 'active' else 'off'


def identity():
    return bounded.identity(VERSION, mode(), configured_path(), load)


def validate(artifact):
    return bounded.validate_consensus(artifact, {
        'format': FORMAT, 'vibe': 'uplift', 'aggregation': AGGREGATION, 'weights': WEIGHTS,
        'training_aggregation': TRAINING_AGGREGATION}, TARGETS)


load = bounded.consensus_loader(validate, MAX_BYTES)


def score(model, values):
    values = bounded.chunks(values)
    native, scores = {}, {}
    for source, targets in TARGETS.items():
        expert = model['header']['experts'][source]
        attributes = bounded.native_attributes(expert['model'], targets, values)
        native[source] = attributes
        scores[source] = mean(attributes.values())
    return {'score': sum(scores[source] * weight for source, weight in WEIGHTS.items()),
            'native': native, 'source_scores': scores, 'sample_count': len(values),
            'aggregation': AGGREGATION, 'sha256': model['sha256'],
            'score_semantics': 'independent_uncalibrated_suitability'}


def apply(samples, prediction):
    path = configured_path()
    return bounded.apply(samples, prediction, selected_mode=mode(), path=path,
                         loader=load, scorer=score, vibe='uplift')
