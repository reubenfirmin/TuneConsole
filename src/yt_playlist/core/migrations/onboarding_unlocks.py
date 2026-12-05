"""Remember when the current main Home path first became fully available."""
import math

from yt_playlist.repos import worker_settings


COMPLETE_KEY = 'home_main_unlocks_complete_at'
RESET_KEY = 'home_main_unlocks_reset_at'


def _time(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def timeline(conn):
    return (_time(worker_settings.read(conn, COMPLETE_KEY)),
            _time(worker_settings.read(conn, RESET_KEY)))


