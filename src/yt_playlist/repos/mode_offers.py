"""The first mode offered in each lane of a Home menu rotation."""
import json
import sqlite3

from yt_playlist.repos import worker_settings
from . import legacy_mode_payloads


PREFIX = 'taste_mode_offers:'
VIEW = 'taste_mode_offers'


def offers(conn, epoch):
    return json.loads(worker_settings.read(conn, PREFIX + str(epoch), '{}'))


def save(conn, epoch, values):
    worker_settings.save(conn, PREFIX + str(epoch), json.dumps(values, ensure_ascii=False))


def record(conn, epoch, rows, now):
    epoch, now = int(epoch), float(now)
    with conn.atomic(join=True):
        values = offers(conn, epoch)
        updated = False
        for row in rows:
            lane, mode_id = row[0], int(row[1])
            if lane is None or now != now or str(lane) in values:
                continue
            if not legacy_mode_payloads.exists(conn, mode_id):
                raise sqlite3.IntegrityError('FOREIGN KEY constraint failed')
            values[str(lane)] = [mode_id, None, row[2] if len(row) > 2 else None, now]
            updated = True
        if updated:
            save(conn, epoch, values)
