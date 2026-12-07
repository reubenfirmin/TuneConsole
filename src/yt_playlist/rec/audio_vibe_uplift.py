"""PMEmo valence for independent Uplift suitability.

The broader positivity consensus weakened listening-purpose ordering and the
catalog forecasts trained on it. Keep the selected native head independent of
listener feedback at runtime; saved judgments evaluate the offline mapping.
"""
from pathlib import Path

from yt_playlist.rec import audio_vibe_runtime as bounded

FORMAT = 'audio-vibe-uplift-1'
MAX_BYTES = 256 * 1024
DEFAULT_PATH = Path(__file__).with_name('data') / 'uplift-vibes.json'
ENVIRONMENT_KEY = 'YT_PLAYLIST_AUDIO_VIBE_UPLIFT_MODEL'
MODE_KEY = 'YT_PLAYLIST_AUDIO_VIBE_UPLIFT_MODE'
TARGETS = {'pmemo': ['valence']}
WEIGHTS = {'pmemo': 1.}
AGGREGATION = 'mean_clipped_native_then_fixed_map'
TRAINING_AGGREGATION = 'mean_embedding_per_annotated_recording'


SPEC = bounded.VibeSpecialistSpec(
    vibe='uplift', format=FORMAT, default_path=DEFAULT_PATH,
    environment_key=ENVIRONMENT_KEY, mode_key=MODE_KEY, max_bytes=MAX_BYTES,
)
configured_path = SPEC.configured_path
mode = SPEC.mode


def validate(artifact):
    return bounded.validate_consensus(artifact, {
        'format': FORMAT, 'vibe': 'uplift', 'aggregation': AGGREGATION, 'weights': WEIGHTS,
        'training_aggregation': TRAINING_AGGREGATION}, TARGETS)


load = bounded.consensus_loader(validate, MAX_BYTES)


def score(model, values):
    return bounded.score_consensus(model, values, targets=TARGETS, weights=WEIGHTS, aggregation=AGGREGATION)


def apply(samples, prediction):
    return SPEC.apply(samples, prediction, loader=load, scorer=score)
