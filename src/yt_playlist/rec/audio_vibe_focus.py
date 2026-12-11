"""Frozen Reading/Studying heads for independent Focus suitability."""
from pathlib import Path
from statistics import mean

from yt_playlist.core import audio_embedding
from yt_playlist.core.audio_model_files import artifact_loader
from yt_playlist.rec import audio_vibe_runtime as bounded

FORMAT = 'audio-vibe-focus-1'
MAX_BYTES = 64 * 1024
DEFAULT_PATH = Path(__file__).with_name('data') / 'focus-vibes.json'
ENVIRONMENT_KEY = 'YT_PLAYLIST_AUDIO_VIBE_FOCUS_MODEL'
MODE_KEY = 'YT_PLAYLIST_AUDIO_VIBE_FOCUS_MODE'
VIBE = 'concentrate'
TARGETS = ['Usage-Reading', 'Usage-Studying']
AGGREGATION = 'mean_clipped_activity_predictions'
TRAINING_AGGREGATION = 'mean_embedding_per_annotated_recording'


SPEC = bounded.VibeSpecialistSpec(
    vibe=VIBE, format=FORMAT, default_path=DEFAULT_PATH,
    environment_key=ENVIRONMENT_KEY, mode_key=MODE_KEY, max_bytes=MAX_BYTES,
)
configured_path = SPEC.configured_path
mode = SPEC.mode


def validate(artifact):
    bounded.validate_header(
        artifact,
        {'format': FORMAT, 'vibe': VIBE, 'procedure': 'direct', 'target_names': TARGETS,
         'weights': [.5, .5], 'aggregation': AGGREGATION, 'training_aggregation': TRAINING_AGGREGATION},
        label='Focus model',
    )
    if (type(artifact.get('training_rows')) is not int or artifact['training_rows'] <= 0
            or not isinstance(artifact.get('heads'), list) or len(artifact['heads']) != len(TARGETS)):
        raise ValueError('Incompatible Focus model')
    for head in artifact['heads']:
        bounded.validate_stage(head, audio_embedding.DIMENSIONS, 1, allow_rff=False)
    return artifact


load = artifact_loader(lambda artifact: {'header': validate(artifact)}, MAX_BYTES)


def score(model, values):
    values = bounded.chunks(values)
    native = {target: mean(bounded.predict(head, row)[0] for row in values)
              for target, head in zip(TARGETS, model['header']['heads'], strict=True)}
    return bounded.score_result(
        mean(native.values()), native=native, sample_count=len(values),
        aggregation=AGGREGATION, sha256=model['sha256'],
    )


def apply(samples, prediction):
    return SPEC.apply(samples, prediction, loader=load, scorer=score)
