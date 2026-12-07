"""Frozen source-native consensus for independent Relax suitability.

Predict and clip each excerpt before averaging native attributes. The fixed
linear mappings then combine Emotify, Soundtracks, ManyMusic and Memo evidence.
"""
from pathlib import Path

from yt_playlist.rec import audio_vibe_runtime as bounded

FORMAT = 'audio-vibe-relax-1'
MAX_BYTES = 256 * 1024
DEFAULT_PATH = Path(__file__).with_name('data') / 'relax-vibes.json'
ENVIRONMENT_KEY = 'YT_PLAYLIST_AUDIO_VIBE_RELAX_MODEL'
MODE_KEY = 'YT_PLAYLIST_AUDIO_VIBE_RELAX_MODE'
TARGETS = {'emotify-artist': ['calmness', 'tension'],
           'soundtracks-all': ['energy', 'tension', 'tender'],
           'manymusic-natural': ['valence', 'arousal'],
           'manymusic-generated': ['valence', 'arousal'],
           'memo2496-pilot': ['valence', 'arousal']}
WEIGHTS = {'emotify-artist': .5, 'soundtracks-all': .25,
           'manymusic-natural': .0625, 'manymusic-generated': .0625, 'memo2496-pilot': .125}
AGGREGATION = 'mean_clipped_native_then_fixed_map'


SPEC = bounded.VibeSpecialistSpec(
    vibe='relax', format=FORMAT, default_path=DEFAULT_PATH,
    environment_key=ENVIRONMENT_KEY, mode_key=MODE_KEY, max_bytes=MAX_BYTES,
)
configured_path = SPEC.configured_path
mode = SPEC.mode


def validate(artifact):
    return bounded.validate_consensus(artifact, {
        'format': FORMAT, 'vibe': 'relax', 'aggregation': AGGREGATION, 'weights': WEIGHTS}, TARGETS)


load = bounded.consensus_loader(validate, MAX_BYTES)


def _source_score(source, attributes):
    if source == 'emotify-artist':
        return (attributes['calmness'] + 1 - attributes['tension']) / 2
    if source == 'soundtracks-all':
        return (2 - attributes['energy'] - attributes['tension'] + attributes['tender']) / 3
    return (1 - attributes['arousal'] + attributes['valence']) / 2


def score(model, values):
    return bounded.score_consensus(
        model, values, targets=TARGETS, weights=WEIGHTS,
        aggregation=AGGREGATION, source_map=_source_score,
    )


def apply(samples, prediction):
    return SPEC.apply(samples, prediction, loader=load, scorer=score)
