"""Normal audio-metadata collection, with separately gated developer labels."""
import logging
import math
from typing import Annotated, Literal
from uuid import UUID

from anyio import CapacityLimiter, fail_after, to_thread
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from yt_playlist.core.features import audio_vibes_enabled
from yt_playlist.core.activity import WorkBudgetExceeded, activity_for, work_budget
from yt_playlist.core.db_reads import READ_SECONDS
from yt_playlist.core import audio_embedding
from yt_playlist.rec import audio_vibe_feedback, audio_vibe_prediction, audio_vibe_session, home_vibe
from .bridge import DEV_EXTENSION_ID, EXTENSION_ID

logger = logging.getLogger(__name__)

Number = Annotated[float, Field(allow_inf_nan=False, ge=-100, le=100)]
Time = Annotated[float, Field(allow_inf_nan=False, ge=0, le=86400)]
Tag = Annotated[str, Field(min_length=1, max_length=64)]
Score = Annotated[float, Field(allow_inf_nan=False, ge=0, le=1)]
Vibe = Literal['relax', 'concentrate', 'cruise', 'energize', 'uplift', 'release']


class Metadata(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Trait(Metadata):
    score: Number
    per_patch: Annotated[list[Number], Field(min_length=1, max_length=8)]

    @model_validator(mode='after')
    def mean_matches(self):
        if not math.isclose(self.score, sum(self.per_patch) / len(self.per_patch), abs_tol=.0001):
            raise ValueError('Trait mean must match its patches')
        return self


Scalar = Annotated[float, Field(allow_inf_nan=False, ge=-1e12, le=1e12)]
Positive = Annotated[float, Field(allow_inf_nan=False, ge=0, le=1e12)]


class AttributeValues(Metadata):
    integrated_lufs: Scalar | None
    momentary_lufs_mean: Scalar | None
    short_term_lufs_mean: Scalar | None
    excerpt_loudness_range_lu: Positive | None
    tempo_bpm: Annotated[float, Field(ge=40, le=208, allow_inf_nan=False)] | None
    tempo_confidence: Annotated[float, Field(ge=0, le=5.33, allow_inf_nan=False)] | None
    beat_interval_cv: Positive | None
    beat_count: Annotated[int, Field(ge=0, le=1000)]
    rms: Positive
    peak: Positive
    rms_dbfs: Scalar | None
    peak_dbfs: Scalar | None
    crest_factor: Positive | None
    peak_normalized_rms_dbfs: Scalar | None
    clipped_fraction: Score
    zero_crossings_per_second: Annotated[float, Field(ge=0, le=44100, allow_inf_nan=False)]
    spectral_centroid_hz: Positive | None
    spectral_flatness: Positive | None
    spectral_rolloff_hz: Positive | None
    spectral_spread_hz: Positive | None
    spectral_slope: Scalar | None
    spectral_skewness: Scalar | None
    spectral_kurtosis: Scalar | None
    spectral_crest: Positive | None
    perceptual_spread: Positive | None
    perceptual_sharpness: Positive | None
    bark_loudness: Positive | None


class AudioAttributes(Metadata):
    version: Literal['audio-attributes-1']
    sample_rate: Literal[44100]
    channels: Literal[1, 2]
    seconds: Literal[10]
    runtime: Literal['essentia-csp-audio-2']
    meyda_version: Literal['5.6.3']
    scope: Literal['excerpt']
    values: AttributeValues


class Embedding(Metadata):
    version: Literal['musicnn-embedding-1']
    layer: Literal['model/dense/BiasAdd']
    graph_policy: Literal['restore-fused-preactivation-1']
    pooling: Literal['mean_full_patches']
    patches: Annotated[int, Field(ge=1, le=8)]
    values: Annotated[list[Annotated[float, Field(allow_inf_nan=False, ge=-1e6, le=1e6)]],
                      Field(min_length=200, max_length=200)]


class Sample(Metadata):
    id: UUID
    run_id: UUID
    point: Literal['thirty', 'middle', 'two_thirds']
    capture_reason: Literal['scheduled', 'catch_up'] = 'scheduled'
    target_seconds: Time
    position_seconds: Time
    source_position_seconds: Time | None
    duration_seconds: Time | None
    video_id: Annotated[str, Field(min_length=1, max_length=128)]
    title: Annotated[str, Field(max_length=512)]
    artist: Annotated[str, Field(max_length=512)]
    metadata_verified: bool
    source_identity_verified: Literal[False] = False
    recommendation_adoption: Literal[False] = False
    raw_audio_retained: Literal[False] = False
    analysis_location: Literal['youtube_tab']
    audio_transferred_to_app: Literal[False]
    analysed_seconds: Annotated[float, Field(ge=8, le=10, allow_inf_nan=False)]
    audio_attributes: AudioAttributes | None = None
    embedding: Embedding | None = None
    tags: Annotated[dict[Tag, Score], Field(min_length=50, max_length=50)]
    traits: Annotated[dict[Tag, Trait], Field(min_length=6, max_length=6)] | None = None
    model: Annotated[str, Field(min_length=1, max_length=128)]
    model_version: Annotated[str, Field(min_length=1, max_length=64)]
    mood_versions: Annotated[dict[Tag, Annotated[str, Field(max_length=64)]], Field(max_length=5)] | None = None
    artifact_hashes: Annotated[dict[Annotated[str, Field(max_length=160)],
                                   Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')]], Field(max_length=50)]

    @model_validator(mode='after')
    def check_capture(self):
        if self.traits is not None and self.mood_versions is not None:
            if set(self.traits) != {'relaxed', 'aggressive', 'happy', 'sad', 'arousal', 'valence'}:
                raise ValueError('Expected the six native mood outputs')
            for name in ('relaxed', 'aggressive', 'happy', 'sad'):
                if any(not 0 <= number <= 1 for number in self.traits[name].per_patch):
                    raise ValueError('Invalid binary mood output')
            if set(self.mood_versions) != {'relaxed', 'aggressive', 'happy', 'sad', 'deam'}:
                raise ValueError('Expected provenance for all five mood models')
        elif self.model_fields_set & {'traits', 'mood_versions'} or self.embedding is None:
            raise ValueError('Expected a frozen embedding or the complete legacy mood outputs')
        if self.capture_reason == 'scheduled' and abs(self.position_seconds - self.target_seconds) > 5:
            raise ValueError('Excerpt missed its scheduled position')
        if self.capture_reason == 'catch_up' and self.position_seconds < self.target_seconds:
            raise ValueError('A replacement excerpt cannot precede its scheduled point')
        target = 30 if self.point == 'thirty' else (
            self.duration_seconds * (.5 if self.point == 'middle' else 2 / 3)
            if self.duration_seconds is not None else None)
        if target is None or abs(target - self.target_seconds) > .1:
            raise ValueError('Invalid scheduled sampling point')
        if self.duration_seconds is not None and self.position_seconds + 10 > self.duration_seconds + .5:
            raise ValueError('Excerpt does not fit within this song')
        if self.embedding is not None:
            audio_embedding.signature(self.model_dump())
            seconds = ((self.embedding.patches * 187 - 1) * 256 + 512) / 16000
            if (not math.isclose(self.analysed_seconds, seconds, abs_tol=.0001)
                    or any(len(trait.per_patch) != self.embedding.patches for trait in (self.traits or {}).values())):
                raise ValueError('Embedding coverage must match the captured prediction patches')
        return self


class Playback(Metadata):
    run_id: UUID
    video_id: Annotated[str, Field(min_length=1, max_length=128)]
    title: Annotated[str, Field(max_length=512)]
    artist: Annotated[str, Field(max_length=512)]


class Feedback(Metadata):
    run_id: UUID
    sample_ids: Annotated[list[UUID], Field(max_length=3)]
    taxonomy_version: Literal['audio-session-targets-1']
    vibes: Annotated[list[Vibe], Field(max_length=6)]

    @model_validator(mode='after')
    def unique_vibes(self):
        if len(self.vibes) != len(set(self.vibes)):
            raise ValueError('Choose each vibe at most once')
        return self


class Failure(Metadata):
    run_id: UUID
    point: Literal['thirty', 'middle', 'two_thirds']
    attempt: Annotated[int, Field(ge=1, le=10000)]
    phase: Literal['capturing', 'analysing', 'saving']
    message: Annotated[str, Field(min_length=1, max_length=512)]


class BrowserDiagnostic(Metadata):
    page_id: Annotated[str, Field(min_length=1, max_length=64)]
    asset_version: Annotated[str, Field(max_length=64)]
    event: Literal['started', 'cards_ready', 'cards_failed', 'cards', 'card_blocked',
                   'extension_connecting', 'extension_ready', 'extension_legacy',
                   'extension_unavailable', 'playback', 'request_failed']
    path: Annotated[str, Field(max_length=256)]
    reason: Annotated[str, Field(max_length=64)] | None = None
    detail: Annotated[str, Field(max_length=256)] | None = None
    extension_id: Annotated[str, Field(max_length=128)] | None = None
    extension_version: Annotated[str, Field(max_length=64)] | None = None
    protocol: Annotated[str, Field(max_length=16)] | None = None
    run_id: UUID | None = None
    video_id: Annotated[str, Field(max_length=128)] | None = None
    connected: bool | None = None
    paused: bool | None = None
    snapshot_age: Time | None = None
    card_count: Annotated[int, Field(ge=0, le=100000)] | None = None
    card_visible: bool | None = None
    can_label: bool | None = None
    samples: Annotated[int, Field(ge=0, le=3)] | None = None
    runtime_available: bool | None = None
    locks_available: bool | None = None
    secure_context: bool | None = None
    api_status: Annotated[int, Field(ge=0, le=599)] | None = None


def require_enabled():
    if not audio_vibes_enabled():
        raise HTTPException(404)


async def parse(request, schema):
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 65536:
            raise HTTPException(413, 'Vibe metadata exceeded its limit')
    try:
        # JSON mode accepts UUID strings while strict mode rejects coerced numbers.
        value = schema.model_validate_json(bytes(body)).model_dump(mode='json')
        # Preserve sample content addresses across retries by omitting fields
        # outside the capture's format, including embeddings in older payloads.
        if schema is Sample:
            for field in ('embedding', 'traits', 'mood_versions'):
                if value[field] is None:
                    value.pop(field)
        return value
    except (ValidationError, ValueError):
        raise HTTPException(422, 'Invalid vibe metadata') from None


def build(ctx):
    from yt_playlist.web.context import Ctx
    router = APIRouter()
    ctx.templates.env.globals['audio_vibes_enabled'] = audio_vibes_enabled
    ctx.templates.env.globals['audio_vibe_extension_ids'] = [DEV_EXTENSION_ID, EXTENSION_ID]
    choices = {
        key: {'label': audio_vibe_prediction.LABELS[key],
              'attribute_label': audio_vibe_prediction.ATTRIBUTE_LABELS[key],
              'description': preset['description']}
        for key, preset in home_vibe.PRESETS.items()}
    ctx.templates.env.globals['audio_vibe_choices'] = choices
    ctx.templates.env.globals['audio_vibe_taxonomy_version'] = audio_vibe_prediction.TAXONOMY_VERSION

    restores = CapacityLimiter(1)

    def restore_state(run_id, video_id):
        with ctx.store.read_view(pinned=True) as reader:
            return Ctx.audio_capture(ctx, choices=choices, reader=reader).state(run_id, video_id)

    def persist_audio(command, *args):
        # Admission survives HTTP cancellation through Activity.to_thread. Keep
        # publication, response reads/prediction and encoding in the same worker.
        try:
            result = command(*args)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        return JSONResponse(result)

    @router.post('/audio-vibes/runs')
    async def started(request: Request):
        value = await parse(request, Playback)
        return await activity_for(ctx).to_thread(persist_audio, Ctx.audio_capture(ctx, choices=choices).started, value)

    @router.get('/audio-vibes/runs/{run_id}')
    async def run(run_id: str, video_id: Annotated[str | None, Query(min_length=1, max_length=128)] = None):
        try:
            run_id = str(UUID(run_id))
        except ValueError:
            raise HTTPException(422, 'Invalid playback run') from None
        # Queue off the request workers. A browser restoring many cards must
        # leave both DB admission and request workers available for playback.
        with work_budget(READ_SECONDS):
            try:
                with fail_after(READ_SECONDS):
                    return await to_thread.run_sync(restore_state, run_id, video_id, limiter=restores)
            except TimeoutError:
                raise WorkBudgetExceeded('Playback card restore exceeded its read budget') from None

    @router.post('/audio-vibes/samples')
    async def sample(request: Request):
        value = await parse(request, Sample)
        return await activity_for(ctx).to_thread(persist_audio, Ctx.audio_capture(ctx, choices=choices).sample, value)

    @router.post('/audio-vibes/feedback')
    async def feedback(request: Request):
        require_enabled()
        value = await parse(request, Feedback)
        return await activity_for(ctx).to_thread(persist_audio, Ctx.audio_capture(ctx, choices=choices).feedback,
            value['run_id'], value['sample_ids'], value['vibes'], value['taxonomy_version'])

    @router.post('/audio-vibes/failures')
    async def failure(request: Request):
        value = await parse(request, Failure)
        logger.warning('Audio vibe attempt failed: run=%s point=%s attempt=%s phase=%s message=%r',
                       value['run_id'], value['point'], value['attempt'], value['phase'], value['message'])
        return {'recorded': True}

    @router.post('/audio-vibes/diagnostics')
    async def diagnostic(request: Request):
        value = await parse(request, BrowserDiagnostic)
        logger.info('Audio vibe browser: %s', {key: item for key, item in value.items() if item is not None})
        return {'recorded': True}

    return router
