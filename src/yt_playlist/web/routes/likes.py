"""Toggle a song's membership in YouTube's Liked Music (the heart on a song row)."""
from fastapi import APIRouter, Form, Request
from starlette.concurrency import run_in_threadpool


def build(ctx) -> APIRouter:
    router = APIRouter()
    templates, logger = ctx.templates, ctx.logger

    @router.get('/track/rating')
    def read_rating(video_id: str):
        from yt_playlist.library.ratings import main_rating
        return {'status': (main_rating(ctx.store, video_id) or {}).get('status', 'INDIFFERENT')}

    @router.post("/track/like")
    async def track_like(request: Request, video_id: str = Form(...), on: str = Form("")):
        try:
            recording = await run_in_threadpool(ctx.store.tracks.recording_for_source, video_id)
            from yt_playlist.web.context import Ctx
            if recording is not None:
                result = await Ctx.playback_commands(ctx).rate_recording(
                    recording, 'LIKE' if on else 'INDIFFERENT', advance=False)
            else:
                result = await Ctx.playback_commands(ctx).rate('like', video_id,
                    'LIKE' if on else 'INDIFFERENT', advance=False)
        except Exception:  # noqa: BLE001
            logger.exception("like toggle failed")
            return {'ok': False}
        return {'ok': bool(result.get('ok'))}

    return router
