"""Frozen activation, energy and power consensus for Energize suitability."""
from pathlib import Path

from yt_playlist.rec import audio_vibe_runtime as bounded

FORMAT = 'audio-vibe-energize-1'
MAX_BYTES = 256 * 1024
DEFAULT_PATH = Path(__file__).with_name('data') / 'energize-vibes.json'
ENVIRONMENT_KEY = 'YT_PLAYLIST_AUDIO_VIBE_ENERGIZE_MODEL'
MODE_KEY = 'YT_PLAYLIST_AUDIO_VIBE_ENERGIZE_MODE'
TARGETS = {'deam': ['arousal'], 'pmemo': ['arousal'], 'soundtracks-all': ['energy'],
           'emotify-artist': ['power'], 'manymusic-natural': ['arousal'],
           'manymusic-generated': ['arousal'], 'memo2496-pilot': ['arousal']}
WEIGHTS = {'deam': .125, 'pmemo': .125, 'soundtracks-all': .25, 'emotify-artist': .25,
           'manymusic-natural': .0625, 'manymusic-generated': .0625, 'memo2496-pilot': .125}
AGGREGATION = 'mean_clipped_native_then_fixed_map'
TRAINING_AGGREGATION = 'mean_embedding_per_annotated_recording'
PROCEDURE = 'consensus_no_joy'


SPEC = bounded.VibeSpecialistSpec(
    vibe='energize', format=FORMAT, default_path=DEFAULT_PATH,
    environment_key=ENVIRONMENT_KEY, mode_key=MODE_KEY, max_bytes=MAX_BYTES,
)
configured_path = SPEC.configured_path
mode = SPEC.mode


def validate(artifact):
    return bounded.validate_consensus(artifact, {
        'format': FORMAT, 'vibe': 'energize', 'aggregation': AGGREGATION, 'weights': WEIGHTS,
        'training_aggregation': TRAINING_AGGREGATION, 'procedure': PROCEDURE}, TARGETS)


load = bounded.consensus_loader(validate, MAX_BYTES)


def score(model, values):
    return bounded.score_consensus(model, values, targets=TARGETS, weights=WEIGHTS, aggregation=AGGREGATION)


def apply(samples, prediction):
    return SPEC.apply(samples, prediction, loader=load, scorer=score)
