"""TV preparation outcome; replacing a display pool cannot erase this state."""
import json

from yt_playlist.core.sql import fetch_in_chunks
from yt_playlist.repos import genre_identity, recommendation_work, worker_settings
from yt_playlist.repos.recommendation_work import finite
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

    @lookup_read
    def tuning(self):
        value = TV.read(self.conn, 'tuning')
        if value is None:
            return None
        genres = value.get('genres') or []
        redirects = dict(fetch_in_chunks(
            self.conn,
            'SELECT key, redirect_key FROM genre_catalog WHERE key IN ({}) AND redirect_key IS NOT NULL',
            [genre for genre, _ in genres if genre is not None],
        ))
        resolved_genres = [redirects.get(genre, genre) if genre is not None else label
                           for genre, label in genres]
        return {'until': value['until'], 'genres': resolved_genres}

    @synchronized
    def save_tuning(self, genres, until):
        until = finite(until)
        if (not isinstance(genres, list) or len(genres) > 100
                or any(not isinstance(item, str) or not 0 < len(item) <= 100 for item in genres)):
            raise ValueError('Unsupported TV genre selections')
        with self.conn.atomic():
            ordered = []
            for label in genres:
                resolved, _ = genre_identity.resolve(self.conn, label)
                ordered.append((resolved, None if resolved else label))
            TV.write(self.conn, 'tuning', {'until': until, 'genres': ordered})

    @synchronized
    def clear_tuning(self):
        with self.conn.atomic():
            TV.clear(self.conn, 'tuning')
