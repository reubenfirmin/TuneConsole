"""Separate higher and lower measured suitability within each Vibe."""
from collections import defaultdict
from math import fsum


def boundaries(measurements):
    by_vibe = defaultdict(list)
    for vibe, score in measurements:
        by_vibe[vibe].append(score)
    return {vibe: floor for vibe, scores in by_vibe.items()
            if (floor := upper_range_floor(scores)) is not None}


def upper_range_floor(scores):
    """Find the two score ranges with the least within-range squared error."""
    values = sorted(scores)
    if not values or values[0] == values[-1]:
        return None
    count = len(values)
    mean = fsum(values) / count
    residual = 0.0
    best_gain = 0.0
    floor = None
    for left_count, (lower, upper) in enumerate(zip(values, values[1:]), 1):
        residual += lower - mean
        if lower == upper:
            continue
        # The squared error removed by separating these values into two means.
        gain = residual ** 2 * count / (left_count * (count - left_count))
        if gain >= best_gain:
            best_gain = gain
            midpoint = lower + (upper - lower) / 2
            floor = midpoint if lower < midpoint else upper
    return floor
