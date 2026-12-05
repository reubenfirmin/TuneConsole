"""Exercise the paid-request controller against migration-test connections."""
from threading import RLock
from types import SimpleNamespace

from yt_playlist.controllers.album_descriptions import AlbumDescriptions
from yt_playlist.repos.album_descriptions import AlbumDescriptionsRepo


def service(conn):
    database = SimpleNamespace(conn=conn, _lock=RLock(), _db_path=None)
    return AlbumDescriptions(AlbumDescriptionsRepo(database))


def claim(conn, album_id, configuration, credential, daily_limit, now):
    return service(conn).claim(album_id, configuration, credential, daily_limit, now)


def authorize(conn, request_id, token, credential, daily_limit, now):
    return service(conn).authorize(request_id, token, credential, daily_limit, now)


def finish(conn, request_id, token, record, now):
    return service(conn).finish(request_id, token, record, now)


def usage(conn, now):
    return service(conn).requests_today(now)


def result(conn, request_id):
    return service(conn).result(request_id)
