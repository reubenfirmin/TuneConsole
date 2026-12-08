"""Playback and local edits for ordinary playlists."""
from typing import Literal

from fastapi import APIRouter, Form, HTTPException
from fastapi.responses import RedirectResponse, Response

from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.core.music_api_contract import PlayMusic
from yt_playlist.composition.music_api_composition import music_api


def build(ctx):
    router = APIRouter()

    @router.post('/playlist/{pid}/edit')
    def edit(pid: int, revision: str = Form(max_length=32),
             action: Literal['up', 'down', 'remove', 'settings', 'undo'] = Form(),
             occurrence: int | None = Form(None), title: str = Form('', max_length=300)):
        try:
            found = ctx.store.playlists.edit_device_playlist(pid, revision, action, occurrence=occurrence,
                title=title)
        except ActionInputError:
            return Response(status_code=409, headers={'HX-Reswap': 'none'})
        if not found:
            raise HTTPException(404, 'Playlist not found')
        return RedirectResponse(f'/playlist/{pid}', status_code=303)

    @router.get('/playback/playlist/{pid}/continuation')
    def continuation(pid: int, after: int, source: Literal['all', 'local', 'youtube'] = 'all'):
        ctx.first_sounds.extend(pid, after)
        try:
            entries = music_api(ctx).queue(PlayMusic(kind='playlist', id=pid, source=source))
        except ValueError:
            return {'entries': []}
        for index, entry in enumerate(entries):
            if entry['occurrenceId'] == after:
                return {'entries': entries[index + 1:]}
        return {'entries': []}

    @router.get('/playback/playlist/{pid}/{occurrence}')
    def playback(pid: int, occurrence: int, media_id: str | None = None, video_id: str | None = None,
                 source: Literal['all', 'local', 'youtube'] = 'all'):
        ctx.first_sounds.extend(pid, occurrence)
        return {'entry': music_api(ctx).playlist_source(pid, occurrence, source=source,
                                                      media_id=media_id, video_id=video_id)}

    @router.get('/playlist/{pid}/source/{occurrence}')
    def source_choices(pid: int, occurrence: int):
        choices = music_api(ctx).playlist_source_choices(pid, occurrence)
        if choices is None:
            raise HTTPException(404, 'Playlist occurrence not found')
        playlist = ctx.store.playlists.device_playlist(pid)
        return {**choices, 'revision': playlist['content_hash']}

    @router.post('/playlist/{pid}/source/{occurrence}')
    def source_choice(pid: int, occurrence: int, revision: str = Form(max_length=32),
                      policy: Literal['automatic', 'local', 'youtube', 'pin'] = Form(),
                      pin: int | None = Form(None)):
        if policy == 'pin' and pin is None:
            raise HTTPException(422, 'Choose a source')
        try:
            changed = music_api(ctx).set_playlist_source(pid, occurrence, revision,
                policy=None if policy in ('automatic', 'pin') else policy,
                pin=pin if policy == 'pin' else None)
        except ActionInputError:
            return Response(status_code=409)
        if not changed:
            raise HTTPException(404, 'Playlist occurrence not found')
        return {'saved': True}

    return router
