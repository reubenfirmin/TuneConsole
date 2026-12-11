"""Co-membership rules for present-day and causal recommendation training."""
from collections import Counter

from yt_playlist.util.years import decade

ARTIST_CAP = 50
CONTENT_CAP = 80
COHERENT_PLAYLIST_MIN_TAGGED = 10
COHERENT_PLAYLIST_SHARE = 0.60
EXCLUDED_VIDEO_TYPES = ('MUSIC_VIDEO_TYPE_UGC',)


def grouped(rows, eligible, *, cap=None):
    groups = {}
    for group, key in rows:
        if key in eligible:
            groups.setdefault(group, set()).add(key)
    return [list(keys) for keys in groups.values() if len(keys) > 1 and (cap is None or len(keys) <= cap)]


def split_group(keys, years, *, cap):
    """Split an oversized artist/album group into bounded decade sub-baskets instead of dropping it."""
    ordered = sorted(keys)
    if len(ordered) <= 1:
        return []
    if cap is None or len(ordered) <= cap:
        return [ordered]
    by_decade = {}
    for key in ordered:
        by_decade.setdefault(decade(years.get(key)), []).append(key)
    baskets = []
    leftovers = []
    for bucket, items in sorted(by_decade.items(), key=lambda kv: (kv[0] is None, kv[0] or 0)):
        if len(items) == 1:
            leftovers.extend(items)
        elif len(items) <= cap:
            baskets.append(items)
        else:
            for start in range(0, len(items), cap):
                chunk = items[start:start + cap]
                if len(chunk) > 1:
                    baskets.append(chunk)
                else:
                    leftovers.extend(chunk)
    if leftovers:
        if baskets:
            baskets[0] = baskets[0] + leftovers
        elif len(leftovers) > 1:
            baskets.append(leftovers)
    return baskets


def split_grouped(rows, eligible, years, *, cap):
    """Group co-memberships, splitting oversized groups into bounded sub-baskets."""
    groups = {}
    for group, key in rows:
        if key in eligible:
            groups.setdefault(group, set()).add(key)
    result = []
    for keys in groups.values():
        result.extend(split_group(keys, years, cap=cap))
    return result


def coherent_playlist_ids(playlist_genres, axes, *,
                          min_tagged=COHERENT_PLAYLIST_MIN_TAGGED,
                          share=COHERENT_PLAYLIST_SHARE):
    """Return large playlist IDs whose genre-tagged tracks concentrate in one genre family."""
    coherent = set()
    for pid, genre_list in playlist_genres.items():
        families = [axes[genre][0] for genre in genre_list if genre and genre in axes]
        if len(families) >= min_tagged:
            top = Counter(families).most_common(1)[0][1]
            if top / len(families) >= share:
                coherent.add(pid)
    return coherent


def content(rows, eligible, axes):
    families, years, genre_decades = [], [], []
    for row in rows:
        key = row['key']
        if key not in eligible:
            continue
        genre = (row['genre'] or '').strip()
        year = decade(row['year'])
        if genre:
            families.append((axes[row['genre']][0], key))
        if year is not None:
            years.append((year, key))
        if genre and year is not None:
            genre_decades.append(((genre.lower(), year), key))
    return (grouped(families, eligible, cap=CONTENT_CAP)
            + grouped(years, eligible, cap=CONTENT_CAP)
            + grouped(genre_decades, eligible, cap=CONTENT_CAP))


def content_summary(rows, axes, inspect_keys=()):
    """Count eligible content baskets and report which `inspect_keys` belong to one."""
    families, years, genre_decades = {}, {}, {}
    for row in rows:
        key = row['key']
        genre = (row['genre'] or '').strip()
        year = decade(row['year'])
        if genre:
            families.setdefault(axes[row['genre']][0], set()).add(key)
        if year is not None:
            years.setdefault(year, set()).add(key)
        if genre and year is not None:
            genre_decades.setdefault((genre.lower(), year), set()).add(key)
    count = 0
    matched = set()
    for groups in (families, years, genre_decades):
        for keys in groups.values():
            if 1 < len(keys) <= CONTENT_CAP:
                count += 1
                if inspect_keys:
                    matched.update(keys & inspect_keys)
    return count, matched


def historical_coverage(*, eligible, safe_playlists, known_playlists, session_groups):
    return {'eligible_tracks': len(eligible), 'safe_playlists': len(safe_playlists),
            'known_playlists': known_playlists, 'session_baskets': session_groups,
            'mutable_content_baskets_excluded': True,
            'undated_relationship_baskets_excluded': ['album', 'artist']}
