"""Conservative full-recording comparison, separate from playback timeline alignment.

Title/artist and filename video IDs select candidates only. Automatic association
requires independently decoded full audio, near-equal measured duration, agreement
throughout the fingerprint, and no version/credit contradiction. The release
benchmark and the current threshold policy live in experiments/README.md.
"""
from math import isfinite


MATCHER = 'full-chromaprint-recording-v2'


def compare(local, youtube_audio):
    result = {'matcher': MATCHER, 'accepted': False, 'timeline_compatible': False}
    left, right = local.get('values', ()), youtube_audio.get('values', ())
    durations = local.get('duration'), youtube_audio.get('duration')
    if (local.get('algorithm') != 'chromaprint-1' or youtube_audio.get('algorithm') != 'chromaprint-1'
            or not all(isinstance(value, (float, int)) and isfinite(value) and value > 0 for value in durations)
            or not all(type(value) is int and 0 <= value <= 0xffffffff for value in (*left, *right))
            or min(len(left), len(right)) < 64):
        return {**result, 'reason': 'insufficient_audio'}
    delta = abs(durations[0] - durations[1])
    result.update(duration_difference=delta, local_duration=durations[0], youtube_duration=durations[1])
    # The policy intentionally excludes intros, shortened edits, offsets
    # and weak matches. They remain suggestions, never automatic substitutes.
    if delta > .1 or abs(len(left) - len(right)) > 1:
        return {**result, 'reason': 'different_length'}
    count = min(len(left), len(right))
    differences = [(a ^ b).bit_count() for a, b in zip(left, right)]
    overall = sum(differences) / (32 * count)
    windows = [sum(differences[start:start + 64]) / (32 * len(differences[start:start + 64]))
               for start in range(0, count, 64)]
    result.update(differing_bits=overall, worst_window=max(windows), compared_frames=count, offset_frames=0)
    if len(set(left)) < 16 or len(set(right)) < 16:
        return {**result, 'reason': 'insufficient_variation'}
    accepted = overall <= .03 and max(windows) <= .05
    return {**result, 'accepted': accepted, 'reason': 'same_recording' if accepted else 'different_audio'}
