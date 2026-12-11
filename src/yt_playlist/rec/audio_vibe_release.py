"""Exact Jamendo aggression predictor for independent Release suitability.

Only frozen coefficients are needed at runtime. Scores are excerpt-clipped
then averaged; they are not probabilities or comparable with other vibes.
"""
from pathlib import Path
from statistics import mean

from yt_playlist.core import audio_embedding
from yt_playlist.core.audio_model_files import artifact_loader
from yt_playlist.rec import audio_vibe_runtime as bounded

FORMAT = 'audio-vibe-release-1'
MAX_BYTES = 64 * 1024
DEFAULT_PATH = Path(__file__).with_name('data') / 'release-vibes.json'
ENVIRONMENT_KEY = 'YT_PLAYLIST_AUDIO_VIBE_RELEASE_MODEL'
MODE_KEY = 'YT_PLAYLIST_AUDIO_VIBE_RELEASE_MODE'


SPEC = bounded.VibeSpecialistSpec(
    vibe='release', format=FORMAT, default_path=DEFAULT_PATH,
    environment_key=ENVIRONMENT_KEY, mode_key=MODE_KEY, max_bytes=MAX_BYTES,
)
configured_path = SPEC.configured_path
mode = SPEC.mode


def validate(artifact):
    bounded.validate_header(
        artifact,
        {'format': FORMAT, 'target': 'aggressive', 'vibe': 'release', 'aggregation': 'mean_clipped_native'},
        label='Release model',
    )
    if type(artifact.get('training_rows')) is not int or artifact['training_rows'] <= 0:
        raise ValueError('Incompatible Release model')
    bounded.validate_stage(artifact.get('model'), audio_embedding.DIMENSIONS, 1, allow_rff=False)
    return artifact


load = artifact_loader(lambda artifact: {'header': validate(artifact)}, MAX_BYTES)


def score(model, values):
    values = bounded.chunks(values)
    value = mean(bounded.predict(model['header']['model'], row)[0] for row in values)
    return bounded.score_result(
        value, native={'aggressive': value}, sample_count=len(values),
        aggregation='mean_clipped_native', sha256=model['sha256'],
    )


def apply(samples, prediction):
    return SPEC.apply(samples, prediction, loader=load, scorer=score)
