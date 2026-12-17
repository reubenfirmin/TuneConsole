"""One compressed playback envelope per recording, with gaps for unheard sections."""
import math
from threading import Lock

from yt_playlist.core import fao, file_paths

BUCKETS = 100
_EMPTY = bytes([255, 255]) * BUCKETS
_lock = Lock()


def curve_path(root, recording_id):
    return file_paths.sharded_id_path(recording_id, root=root, suffix='.bin')


def read_curve(root, recording_id):
    try:
        data = fao.read(curve_path(root, recording_id), max_bytes=len(_EMPTY)).bytes
    except (FileNotFoundError, fao.CorruptFile, fao.FileBudgetExceeded):
        return _EMPTY
    return data if len(data) == len(_EMPTY) else _EMPTY


def _level(amplitude):
    # Map -60..0 dBFS to a byte, reserving 255 for unmeasured time.
    return round(254 * (1 + math.log10(max(.001, amplitude)) / 3))


def add_levels(root, recording_id, levels):
    """Save heard buckets and return their encoded values, including unchanged repeats."""
    buckets = {}
    for index, power, peak in levels:
        total, count, highest = buckets.get(index, (0, 0, 0))
        buckets[index] = total + power, count + 1, max(highest, peak)
    with _lock:
        previous = read_curve(root, recording_id)
        data = bytearray(previous)
        for index, (total, count, highest) in buckets.items():
            data[2 * index] = _level(math.sqrt(total / count))
            data[2 * index + 1] = _level(highest)
        if data != previous:
            fao.write(curve_path(root, recording_id), bytes(data))
        return [(index, data[2 * index], data[2 * index + 1]) for index in buckets]


def measured_curves(root, recordings):
    curves = {}
    for recording in dict.fromkeys(recordings):
        data = read_curve(root, recording)
        if data != _EMPTY:
            curves[recording] = list(data)
    return curves
