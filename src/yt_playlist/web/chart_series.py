"""Pure plot coordinates for prepared observations. No sampling or scoring."""


def comparison_paths(points, start, end):
    """Both models use the same elapsed time and fixed 0 to 100 percent axes."""
    span = max(1, end - start)
    previous, selected = [], []
    for point in points:
        x = 40 + 620 * (point['at'] - start) / span
        previous.append(f"{x:.2f},{160 - 140 * point['previous_score']:.2f}")
        selected.append(f"{x:.2f},{160 - 140 * point['score']:.2f}")
    return {'previous_path': ' '.join(previous), 'selected_path': ' '.join(selected)}


def frequency_polygon(counts):
    """Connect ten percentage bands, including one empty band at either end."""
    peak = max(counts)
    left, step = 48, 26
    right = left + step * (len(counts) - 1)
    points = [{'x': left + index * step, 'y': 68 - round(count * 50 / peak) if peak else 68}
              for index, count in enumerate(counts)]
    occupied = [index for index, count in enumerate(counts) if count]
    line = points[max(0, occupied[0] - 1):occupied[-1] + 2] if occupied else []
    return {
        'counts': counts, 'total': sum(counts), 'peak': peak,
        'left': left, 'middle': (left + right) / 2, 'right': right,
        'points': ' '.join(f"{point['x']},{point['y']}" for point in line),
        'markers': [points[index] for index in occupied],
    }


def _pct(v, axis_max) -> float:
    """Map an absolute share onto the 0..axis_max axis as a percentage, clamped to [0, 100]."""
    if axis_max <= 0:
        return 0.0
    return max(0.0, min(100.0, v / axis_max * 100.0))


def candle_geometry(row: dict, axis_max: float) -> dict:
    """Map one row's absolute shares onto the 0..axis_max axis as percentages (0-100)."""
    return {
        "bar_pct": _pct(row["close"], axis_max),
        "corpus_pct": _pct(row["corpus_share"], axis_max),
        "open_pct": _pct(row["open"], axis_max) if row["open"] is not None else None,
        "whisker_lo_pct": _pct(row["low"], axis_max),
        "whisker_hi_pct": _pct(row["high"], axis_max),
        "over": row["close"] >= row["corpus_share"] and row["corpus_share"] > 0,
        "trend": row["trend"],
    }
