"""Shared music search: local navigation, catalog results and explicit song saves."""
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from typing import Literal
from uuid import UUID, uuid4
from yt_playlist.core.music_api_contract import PlayMusic
from yt_playlist.rec import search_choices
from yt_playlist.web.routes.music_api import play_music

class SongSave(BaseModel):
    video_id: str = Field(min_length=3, max_length=150)
    query: str = Field(min_length=2, max_length=80)
    onboarding: bool = False
    check: bool = False
    saved: bool = True
    action_id: UUID | None = None
    record_choice: bool = True


class SongPlay(BaseModel):
    video_id: str = Field(min_length=3, max_length=150)
    query: str = Field(min_length=2, max_length=80)
    action_id: UUID


class EntitySave(BaseModel):
    kind: Literal['artist', 'album', 'playlist']
    browse_id: str = Field(min_length=3, max_length=150)
    check: bool = False


def build(ctx) -> APIRouter:
    router = APIRouter()
    store, templates = ctx.store, ctx.templates
    catalog = ctx.music_search()

    @router.get("/search/omni")
    def omni(request: Request, q: str = '', song_source: Literal['all', 'local', 'youtube'] = 'all'):
        result = store.search.omni_search(q)
        return templates.TemplateResponse(request, "_partials/omni_results.html", result)

    @router.get('/search/catalog')
    def songs(q: str = ''):
        try:
            return {'songs': catalog.search(q)}
        except Exception as exc:
            ctx.logger.debug('Catalog song search unavailable', exc_info=True)
            raise HTTPException(503) from exc

    @router.post('/search/songs/save')
    def save(selection: SongSave):
        try:
            result = catalog.save(selection.video_id, selection.query,
                                onboarding=selection.onboarding, check=selection.check, saved=selection.saved,
                                choice_id=str(selection.action_id or uuid4()))
            choice_id = result.pop('choice_id', None)
            if (selection.record_choice and result.get('library_saved') is True
                    and result.get('state') == 'saved' and choice_id):
                recording = store.tracks.recording_for_source(selection.video_id)
                if recording is not None:
                    search_choices.choose(store, recording, choice_id, ctx.now_fn())
            return result
        except ValueError as exc:
            raise HTTPException(422) from exc
        except Exception as exc:
            ctx.logger.warning('Song save response unavailable', exc_info=True)
            raise HTTPException(503) from exc

    @router.post('/search/songs/play')
    async def play(selection: SongPlay):
        intent = ctx.bridge.begin_playback_intent()
        def resolve():
            item = next((item for item in catalog.search(selection.query)
                         if item['video_id'] == selection.video_id), None)
            if item is None:
                raise ValueError('Song is no longer in these search results')
            store.tracks.observe_track(item['video_id'], item['title'], item['artist'], now=ctx.now_fn(),
                year=item.get('year'), year_source='search.year', album_browse_id=item.get('album_browse_id'))
            return store.tracks.recording_for_source(item['video_id'])

        try:
            recording = await ctx.work.to_thread(resolve)
            return await play_music(ctx, PlayMusic(kind='track', id=recording,
                origin='search', action_id=str(selection.action_id)), intent=intent)
        except ValueError as exc:
            raise HTTPException(422) from exc

    @router.get('/search/catalog/sections')
    def sections(q: str = ''):
        try:
            return catalog.sections(q)
        except Exception as exc:
            ctx.logger.debug('Catalog section search unavailable', exc_info=True)
            raise HTTPException(503) from exc

    @router.post('/search/entities/save')
    def save_entity(selection: EntitySave):
        try:
            return catalog.save_entity(selection.kind, selection.browse_id, check=selection.check)
        except ValueError as exc:
            raise HTTPException(422) from exc
        except Exception as exc:
            ctx.logger.warning('Catalog save response unavailable', exc_info=True)
            raise HTTPException(503) from exc

    return router
