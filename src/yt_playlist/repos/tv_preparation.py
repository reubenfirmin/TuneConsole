"""TV preparation outcome; replacing a display pool cannot erase this state."""
import json

from yt_playlist.repos import worker_settings
from yt_playlist.repos import recommendation_work
from yt_playlist.repos.state_document_files import TV
from .base import Repo, lookup_read, synchronized


DRAW = recommendation_work.TV_DRAW_KEY


class TVPreparationRepo(Repo):
    @lookup_read
    def state(self):
        return recommendation_work.read(self.conn, 'tv_preparation')

    @synchronized
    def record(self, failed, now):
        with self.conn.atomic():
            recommendation_work.write(self.conn, 'tv_preparation', {'failed': failed, 'at': now}, now)

    @lookup_read
    def draw(self):
        value = TV.read(self.conn, 'draw')
        if value is None:
            return 0, [], []
        return value['number'], value['recent'], value['last']

    @synchronized
    def record_draw(self, videos):
        with self.conn.atomic():
            number, history, _ = self.draw()
            videos = list(dict.fromkeys(videos))
            history = [video for video in history if video not in videos]
            recent = recommendation_work.video_history(json.dumps(history + videos), recommendation_work.TV_POOL_LIMIT)
            last = recommendation_work.video_history(json.dumps(videos), recommendation_work.TV_QUEUE_LIMIT)
            TV.write(self.conn, 'draw', dict(number=number + 1, recent=recent, last=last))
