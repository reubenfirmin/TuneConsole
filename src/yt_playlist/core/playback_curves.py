"""One compressed playback envelope per recording, with gaps for unheard sections."""
import math
from threading import Lock

from yt_playlist.core import fao, file_paths

# A pair per half second, up to the player clock's 24-hour limit.
MAX_BUCKETS = 86400 * 2
_GAP = b'\xff\xff'
_lock = Lock()


def curve_path(root, recording_id):
    return file_paths.sharded_id_path(recording_id, root=root, suffix='.bin')


def read_curve(root, recording_id):
    try:
        data = fao.read(curve_path(root, recording_id), max_bytes=2 * MAX_BUCKETS).bytes
    except (FileNotFoundError, fao.CorruptFile, fao.FileBudgetExceeded):
        return b''
    if len(data) % 2 or any(rms > peak or (peak == 255 and rms != 255)
                            for rms, peak in zip(data[::2], data[1::2])):
        return b''
    return data


def _level(amplitude):
    # Map -60..0 dBFS to a byte, reserving 255 for unmeasured time.
    return round(254 * (1 + math.log10(max(.001, amplitude)) / 3))


def _resize_curve(previous, bucket_count):
    # Different sources can have different lengths. Keep measured sections
    # at the same relative song positions, even for a lower-resolution file.
    data = bytearray(_GAP * bucket_count)
    size = len(previous) // 2
    if size:
        steps = max(size, bucket_count)
        for i in range(steps):
            src = 2 * (i * size // steps)
            dst = 2 * (i * bucket_count // steps)
            rms = previous[src]
            if rms != 255 and (data[dst] == 255 or rms > data[dst]):
                data[dst:dst + 2] = previous[src:src + 2]
    return data


def add_levels(root, recording_id, levels, *, bucket_count):
    """Save heard buckets and return their encoded values, including unchanged repeats."""
    buckets = {}
    for index, power, peak in levels:
        total, count, highest = buckets.get(index, (0, 0, 0))
        buckets[index] = total + power, count + 1, max(highest, peak)
    with _lock:
        previous = read_curve(root, recording_id)
        resized = len(previous) != 2 * bucket_count
        data = _resize_curve(previous, bucket_count) if resized else bytearray(previous)
        base = list(data) if resized and previous else None
        for index, (total, count, highest) in buckets.items():
            data[2 * index] = _level(math.sqrt(total / count))
            data[2 * index + 1] = _level(highest)
        if data != previous:
            fao.write(curve_path(root, recording_id), bytes(data))
        return [(index, data[2 * index], data[2 * index + 1]) for index in buckets], base


def measured_curves(root, recordings, origins):
    curves = {}
    for recording in recordings:
        # A merge changes where new measurements land. Keep the original
        # files intact and use them only to fill unheard parts of this song.
        data = bytearray(read_curve(root, recording))
        for previous in origins.get(recording, ()):
            if data and 255 not in data:
                break
            earlier = read_curve(root, previous)
            if not earlier:
                continue
            if not data:
                data = bytearray(earlier)
                continue
            if len(earlier) != len(data):
                earlier = _resize_curve(earlier, len(data) // 2)
            for i in range(0, len(data), 2):
                if data[i] == 255:
                    data[i:i + 2] = earlier[i:i + 2]
        if data and data.count(255) != len(data):
            curves[recording] = list(data)
    return curves
