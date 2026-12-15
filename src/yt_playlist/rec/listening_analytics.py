"""Journal capture and prepared listening analytics entry points."""
import json

from yt_playlist.composition.listening_analytics_composition import preparation, calculate_from_reader
from yt_playlist.rec.listening_calculations import SCHEMA, FORMATS, FIELDS, number, document, partition


def capture_start(store, identity, video, playlist, status, at, *, album=False, inline=False):
    from yt_playlist.core.features import listening_charts_enabled
    if not listening_charts_enabled():
        return
    payload = {'album': album} if status is None else {'rating': status, 'album': album}
    args = (identity, 'listen_start', video, None, None, playlist,
            json.dumps(payload), at)
    if inline:
        store.player_events.record_player_event(*args)
    else:
        store.choice_capture.record('listen_start', {'args': list(args)}, at)


def calculate(reader, now):
    return calculate_from_reader(reader, now)


def build(store, now):
    return preparation(store).build(now)
