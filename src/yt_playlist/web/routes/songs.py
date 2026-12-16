"""Actions used by the single, shared song menu on every regular song surface."""
import asyncio
from urllib.parse import urlencode

from yt_playlist.core.activity import activity_for
from yt_playlist.core.action_errors import ActionInputError

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from yt_playlist.controllers.youtube.playlist_writes import PlaylistAddUncertain
from yt_playlist.util.duration import parse_duration
from yt_playlist.util.navigation import playlist_url


class Song(BaseModel):
    video_id: str | None = Field(default=None, min_length=1, max_length=200, pattern=r"^\S+$")
    recording_id: int | None = Field(default=None, gt=0)
    title: str = Field(min_length=1, max_length=1000)
    artist: str = Field(default="", max_length=1000)
    album: str = Field(default="", max_length=1000)
    thumbnail: str | None = None
    album_browse: str | None = None
    duration: int | str | None = None

    @model_validator(mode='after')
    def identity(self):
        if self.recording_id is None and self.video_id is None:
            raise ValueError('A track identity is required')
        return self

    def track(self):
        values = self.model_dump(exclude={"video_id", "duration", "recording_id"})
        if self.recording_id is not None:
            values['recording_id'] = self.recording_id
        return {**values, "videoId": self.video_id,
                "duration": parse_duration(self.duration) if self.duration is not None else None}


class CreatePlaylist(BaseModel):
    song: Song
    name: str = Field(min_length=1, max_length=200)


class AddSong(BaseModel):
    song: Song
    playlist_id: int = Field(gt=0)
    allow_version_conflict: bool = False


class LocalSong(BaseModel):
    local_id: str = Field(pattern=r'^local-[A-Za-z0-9-]{1,100}$')


class EditMetadata(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    song: LocalSong | Song
    title: str | None = Field(default=None, min_length=1, max_length=1000)
    artist: str | None = Field(default=None, max_length=1000)
    album: str | None = Field(default=None, max_length=1000)
    genre: str | None = Field(default=None, max_length=80)
    year: str | None = Field(default=None, pattern=r"^(?:[0-9]{4})?$")


def build(ctx):
    router = APIRouter()
    store = ctx.store

    def unconfirmed_result(exc, *, created):
        playlist = ctx.library_actions().unconfirmed(exc)
        return {"status": "partial", "added": bool(exc.confirmed),
                "url": playlist_url(playlist.id) if playlist else
                       "https://music.youtube.com/playlist?" + urlencode({"list": exc.playlist_id}),
                "title": playlist.title if playlist else "Created playlist" if created else "Playlist",
                "confirmed": len(exc.confirmed), "rejected": len(exc.skipped),
                "uncertain": len(exc.uncertain), "unattempted": len(exc.unattempted),
                "recovery_url": "/actions",
                "message": ("Playlist created, but YouTube has not confirmed this song." if created else
                            "YouTube has not confirmed this song's addition."),
                "guidance": ("Review the playlist and Action Log before retrying. Creating again makes another playlist."
                             if created else "Review the playlist and Action Log before retrying.")}

    @router.get("/songs/metadata")
    def metadata(video_id: str | None = None, local_id: str | None = Query(None, max_length=106),
                 recording_id: int | None = Query(None, gt=0),
                 proposed_genre: str | None = None):
        from yt_playlist.web.context import Ctx
        if sum(value is not None for value in (video_id, local_id, recording_id)) != 1:
            raise HTTPException(422, 'Choose one track')
        if recording_id is not None:
            return Ctx.playlist_queries(ctx).metadata(recording_id=recording_id, proposed_genre=proposed_genre)
        if local_id is not None:
            track = ctx.local_music.metadata(local_id) if ctx.local_music else None
            if track is None:
                raise HTTPException(404, 'This file is no longer registered')
            response = Ctx.playlist_queries(ctx).metadata(local_id=local_id, file_metadata=track,
                                                        proposed_genre=proposed_genre)
            return JSONResponse(response, headers={'Cache-Control': 'no-store'})
        return Ctx.playlist_queries(ctx).metadata(video_id, proposed_genre=proposed_genre)

    @router.post("/songs/metadata")
    def edit_metadata(body: EditMetadata):
        song = body.song
        changes = body.model_dump(exclude={'song'}, exclude_none=True)
        if isinstance(song, LocalSong):
            if not ctx.local_music or not ctx.local_music.edit_metadata(song.local_id, changes):
                raise HTTPException(404, 'This file is no longer registered')
            return {"message": "Metadata saved."}
        if body.album is not None and song.recording_id is None:
            raise HTTPException(422, 'Save this track before editing its album')
        if not changes:
            return {"message": "Metadata saved."}
        ctx.library_actions().metadata(song.video_id, changes, observation={
            'title': song.title, 'artist': song.artist, 'album': song.album,
            'album_browse_id': song.album_browse, 'thumbnail': song.thumbnail,
            'duration_s': parse_duration(song.duration) if song.duration is not None else None,
            'created_at': ctx.now_fn(),
        }, recording_id=song.recording_id)
        return {"message": "Metadata saved."}

    @router.get("/songs/playlists")
    def destinations(video_id: str | None = None, recording_id: int | None = Query(None, gt=0)):
        if (video_id is None) == (recording_id is None):
            raise HTTPException(422, 'Choose one track')
        try:
            return ctx.library_actions().destinations(video_id, recording_id=recording_id)
        except ValueError as exc:
            raise HTTPException(404, 'Track not found') from exc

    @router.post("/songs/create-playlist")
    async def create_playlist(body: CreatePlaylist):
        intent = ctx.bridge.current_playback_intent()
        try:
            # Source selection and acquisition may be slow. The reader owns
            # that work; repository finalizers publish short ordered edits.
            future = activity_for(ctx).start_worker(ctx.library_actions().create_song,
                args=(body.name, body.song.track()), kwargs={'playback_intent': intent},
                name='create song playlist')
            result = await asyncio.shield(asyncio.wrap_future(future))
        except PlaylistAddUncertain as exc:
            return unconfirmed_result(exc, created=True)
        except ActionInputError as exc:
            return JSONResponse(status_code=422, content={"code": exc.code, "detail": str(exc)})
        except Exception as exc:
            ctx.logger.exception("create playlist from song failed")
            raise HTTPException(502, "Creation was not confirmed. Check your playlists before trying again.") from exc
        return {"url": playlist_url(result['db_pid']), "title": result["title"], "added": bool(result["added"]),
                "message": ("Playlist created." if result["added"] else
                            "Playlist created, but YouTube couldn't add this song.")}

    @router.post("/songs/add-to-playlist")
    async def add_song(body: AddSong):
        try:
            options = {'allow_version_conflict': True} if body.allow_version_conflict else {}
            future = activity_for(ctx).start_worker(ctx.library_actions().add_song,
                args=(body.playlist_id, body.song.track()), kwargs=options, name='add song to playlist')
            result = await asyncio.shield(asyncio.wrap_future(future))
            if not result.get("already_present") and not result["added"]:
                raise ActionInputError('song_add_rejected')
        except PlaylistAddUncertain as exc:
            return unconfirmed_result(exc, created=False)
        except ActionInputError as exc:
            return JSONResponse(status_code=409 if exc.code == 'version_conflict' else 422,
                                content={"code": exc.code, "detail": str(exc)})
        except Exception as exc:
            ctx.logger.exception("add song to playlist failed")
            raise HTTPException(502, "Couldn't add the song. Please try again.") from exc
        playlist = result['playlist']
        return {"url": playlist_url(playlist.id), "title": playlist.title,
                "message": ("This song is already in the playlist." if result.get("already_present")
                            else "Song added.")}

    return router
