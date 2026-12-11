"""Public music contract for local clients; command_input defines script input.

IDs identify our recordings, albums, playlists and playback sources. Scores are
never percentages unless their unit explicitly says so; missing values are null.
Local and cloud audio use the same recording, selection and presentation. Source
fields describe playback storage; they must not create a
separate recommendation path or confer a ranking or default-source preference.
"""
from typing import Annotated, Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Scope = Literal['library', 'library_discovery']
Source = Literal['all', 'local', 'youtube']
Vibe = Literal['cruise', 'release', 'relax', 'uplift', 'energize', 'concentrate',
               'specialist_force', 'specialist_activation']

AUDIO = {'bpm': 'bpm', 'danceability': 'danceability', 'loudness': 'loudness',
         'dynamic_complexity': 'dynamic_complexity', 'instrumental': 'instrumental',
         'mood_happy': 'mood_happy', 'mood_sad': 'mood_sad',
         'mood_relaxed': 'mood_relaxed', 'mood_acoustic': 'mood_acoustic'}
METRICS = {*AUDIO, *('vibe.' + v for v in get_args(Vibe)),
           *('prediction.' + v for v in get_args(Vibe))}


class Contract(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)


class NumericRange(Contract):
    minimum: float | None = None
    maximum: float | None = None

    @model_validator(mode='after')
    def ordered(self):
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError('minimum must not exceed maximum')
        return self


class SearchMusic(Contract):
    kind: Literal['tracks', 'albums', 'playlists'] = 'tracks'
    query: str = Field(default='', max_length=300)
    scope: Scope = 'library'
    source: Source = 'all'
    artist: str | None = Field(default=None, max_length=300)
    album: str | None = Field(default=None, max_length=300)
    genre: str | None = Field(default=None, max_length=300)
    year: NumericRange | None = None
    duration_seconds: NumericRange | None = None
    listening_days: NumericRange | None = None
    last_listened_at: NumericRange | None = None
    metrics: dict[str, NumericRange] = Field(default_factory=dict, max_length=32)
    sort: str = 'title'
    descending: bool = False
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=25, ge=1, le=200)


class TrackSelection(Contract):
    track_id: int = Field(gt=0)
    source_id: int | None = Field(default=None, gt=0)
    source_pin_id: int | None = Field(default=None, gt=0)
    source: Source = 'all'

    @model_validator(mode='after')
    def coherent_pin(self):
        if self.source_id is not None and self.source_pin_id is not None and self.source_id != self.source_pin_id:
            raise ValueError('A source pin must select the same copy as source_id')
        return self


class PlayMusic(Contract):
    kind: Literal['track', 'album', 'playlist']
    id: Annotated[int, Field(gt=0)] | Annotated[str, Field(pattern=r'^local-[0-9a-f]{32}$')]
    source: Source = 'all'
    source_id: int | None = Field(default=None, gt=0)
    start_index: int = Field(default=0, ge=0)
    origin: Literal['search'] | None = None
    action_id: str | None = Field(default=None, pattern=r'^[0-9a-fA-F-]{32,36}$')

    @model_validator(mode='after')
    def exact_source(self):
        if isinstance(self.id, str) and self.kind != 'album':
            raise ValueError('A local album ID requires kind album')
        if self.source_id is not None and self.kind != 'track':
            raise ValueError('source_id selects a YouTube source of a single track')
        if self.start_index and self.kind == 'track':
            raise ValueError('start_index requires an ordered tracklist')
        if self.origin is not None and (self.kind != 'track' or self.action_id is None):
            raise ValueError('Search playback requires a track and action identity')
        return self


class CreateMusicPlaylist(Contract):
    name: str = Field(min_length=1, max_length=300)
    tracks: list[TrackSelection] = Field(min_length=1, max_length=10000)
    account_id: int | None = Field(default=None, gt=0)

    @field_validator('name')
    @classmethod
    def named(cls, value):
        value = value.strip()
        if not value:
            raise ValueError('A playlist name is required')
        return value


class AppendMusicPlaylist(Contract):
    playlist_id: int = Field(gt=0)
    tracks: list[TrackSelection] = Field(min_length=1, max_length=10000)


class StartRadio(Contract):
    track_id: int | None = Field(default=None, gt=0)
    playlist_id: int | None = Field(default=None, gt=0)

    @model_validator(mode='after')
    def one_seed(self):
        if self.track_id is not None and self.playlist_id is not None:
            raise ValueError('Choose a starting track or playlist, not both')
        return self


class MusicValue(Contract):
    value: Any = None
    kind: Literal['measurement', 'provider_observation', 'estimate', 'user', 'unknown'] = 'unknown'
    unit: str | None = None
    scale: list[float] | None = None
    source: str | None = None
    model_version: str | None = None
    support: float | None = None
    variance: float | None = None
    provenance: dict[str, Any] = Field(default_factory=dict)


class TrackMetadata(Contract):
    contract_version: Literal['tuneconsole.track.v1'] = 'tuneconsole.track.v1'
    track_id: int
    identity_key: str
    title: str | None = None
    artist: str | None = None
    artist_credits: list[dict[str, Any]] = Field(default_factory=list)
    releases: list[dict[str, Any]] = Field(default_factory=list)
    playlists: list[dict[str, Any]] = Field(default_factory=list)
    groups: list[dict[str, Any]] = Field(default_factory=list)
    year: str | None = None
    duration_seconds: int | None = None
    artwork: str | None = None
    href: str | None = None
    playback_sources: list[dict[str, Any]] = Field(default_factory=list)
    source_metadata: list[dict[str, Any]] = Field(default_factory=list)
    identifiers: list[dict[str, Any]] = Field(default_factory=list)
    genres: list[MusicValue] = Field(default_factory=list)
    listening: dict[str, Any] = Field(default_factory=dict)
    feedback: list[dict[str, Any]] = Field(default_factory=list)
    vibes: dict[str, MusicValue] = Field(default_factory=dict)
    audio_attributes: dict[str, MusicValue] = Field(default_factory=dict)
    musical_character: dict[str, Any] | None = None
    predictions: dict[str, MusicValue] = Field(default_factory=dict)
    personalized_predictions: list[dict[str, Any]] = Field(default_factory=list)
