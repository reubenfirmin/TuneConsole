"""Read a song's current YouTube Liked Music status for uncatalogued videos."""
from fastapi import APIRouter


def build(ctx) -> APIRouter:
    router = APIRouter()

    @router.get('/track/rating')
    def read_rating(video_id: str):
        from yt_playlist.library.ratings import main_rating
        return {'status': (main_rating(ctx.store, video_id) or {}).get('status', 'INDIFFERENT')}

    return router
