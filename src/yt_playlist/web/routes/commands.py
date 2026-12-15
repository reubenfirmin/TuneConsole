"""Tools configuration, input preview and manual execution of user scripts."""
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from yt_playlist.core.command_contract import CommandDefinition, TriggerKind, TRIGGERS, TRIGGER_HELP


class Track(BaseModel):
    model_config = ConfigDict(extra='forbid')
    recording_id: int | None = Field(default=None, gt=0)
    video_id: str | None = None
    local_id: str | None = None


class RunCommands(BaseModel):
    command_id: str
    tracks: list[Track] = Field(min_length=1)


class PreviewCommand(BaseModel):
    track: Track
    trigger: TriggerKind = 'manual'
    playlist_id: int | None = None
    context: dict = Field(default_factory=dict)


class LocalPlayback(BaseModel):
    capture: UUID
    local_id: str
    kind: Literal['now_playing', 'play_complete', 'skip', 'playback_ended']
    position: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    duration: float | None = Field(default=None, ge=0, allow_inf_nan=False)


def build(ctx):
    router = APIRouter()
    commands = ctx.custom_commands

    @router.get('/commands')
    def page(request: Request):
        pending = commands.pending.unfinished_tasks > 0
        initial_state = {
            'definitions': commands.list(),
            'history': {**commands.history.page(0), 'pending': pending},
        }
        return ctx.templates.TemplateResponse(request, 'commands.html', {
            'triggers': TRIGGERS, 'trigger_help': TRIGGER_HELP, 'initial_state': initial_state,
        })

    @router.get('/commands/definitions')
    def definitions():
        return {'items': commands.list()}

    @router.post('/commands/definitions')
    def create(definition: CommandDefinition):
        try:
            return {'id': commands.save(definition)}
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @router.put('/commands/definitions/{key}')
    def update(key: str, definition: CommandDefinition):
        try:
            return {'id': commands.save(definition, key)}
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @router.delete('/commands/definitions/{key}')
    def delete(key: str):
        try:
            commands.delete(key)
            return {'deleted': True}
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @router.get('/commands/history')
    def history(page: int = Query(default=0, ge=0)):
        pending = commands.pending.unfinished_tasks > 0
        return {**commands.history.page(page), 'pending': pending}

    @router.post('/commands/run', status_code=202)
    def run(request: RunCommands):
        try:
            return {'queued': commands.manual(request.command_id, [track.model_dump() for track in request.tracks])}
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @router.post('/commands/preview')
    def preview(request: PreviewCommand):
        try:
            context = request.context.copy()
            if context.keys() & {'id', 'kind', 'timestamp', 'recording_id', 'video_id', 'local_id'}:
                raise ValueError('Event context cannot replace the event identity or selected track')
            if request.playlist_id is not None:
                playlist = commands.playlist(request.playlist_id)
                if playlist is None:
                    raise ValueError('Playlist no longer exists')
                context['playlist'] = playlist
            if request.trigger == 'playlist_changed':
                context.setdefault('changes', {'before': (context.get('playlist') or {}).get('entries', []),
                                               'added': [], 'removed': [], 'reordered': False})
                return commands.preview(commands.event(request.trigger, **context))
            return commands.preview(commands.event(request.trigger, **request.track.model_dump(), **context))
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @router.post('/commands/local-playback', status_code=202)
    def local_playback(request: LocalPlayback):
        # The player owns local start/stop events; listening evidence remains in
        # its existing stream. Retransmitting an event cannot invoke twice.
        token = (str(request.capture), request.kind)
        with commands.lock:
            if token in commands.local_events:
                return {'accepted': True}
            recording = commands.resolve({'local_id': request.local_id})
            if recording is None:
                raise HTTPException(404)
            commands.local_events.append(token)
            from yt_playlist.library.listen_derive import classify_exit
            kind = ('play_complete' if request.kind == 'skip'
                    and classify_exit(request.position, request.duration) == 'completion' else request.kind)
            commands.emit(kind, recording_id=recording, local_id=request.local_id,
                playback_source={'source': 'local', 'local_id': request.local_id}, capture=str(request.capture),
                playback={'position': request.position, 'duration': request.duration})
        if (radio := getattr(ctx, 'radio', None)) is not None and hasattr(radio, 'note_local_playback'):
            radio.note_local_playback(request.local_id, kind)
        return {'accepted': True}

    return router
