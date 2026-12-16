"""Framing and detached candidate rules shared by Home and pool commands."""
from yt_playlist.rec import artist_variety
from yt_playlist.rec.mode_selection import (PROTO_SIZE, CARD_LABELS as _CARD_LABELS,
                                          BAND_LABELS as _BAND_LABELS)

CARD_SURFACES = ('wheelhouse', 'explore', 'comfort', 'fresh')


def bundle_metadata(store):
    comfort = store.recommendations.pool('home', 'all', 'comfort')
    explore = store.recommendations.pool('home', 'all', 'explore')
    if not explore:
        return {}
    return {'comfort_pool': comfort['eligible_count'] if comfort else 0,
            'year_cuts': [explore['year_low'], explore['year_high']] if explore['year_low'] is not None else None}


def _item_dict(it):
    return {'key': getattr(it, 'key', ''), 'video_id': it.video_id, 'title': it.title,
        'local_id': getattr(it, 'local_id', None),
        'artist': it.artist, 'album': getattr(it, 'album', ''), 'thumbnail': it.thumbnail,
        'plays': getattr(it, 'plays', 0), 'reason': getattr(it, 'reason', ''),
        'lane': getattr(it, 'lane', ''), 'genre': getattr(it, 'genre', '') or '',
        'year': getattr(it, 'year', None), 'score': getattr(it, 'score', None)}


def _temporal_item(key, meta, genres, years):
    m = meta.get(key, {})
    return {'key': key, 'video_id': m.get('video_id'), 'local_id': m.get('local_id'), 'title': m.get('title') or '',
        'artist': m.get('artist') or '', 'album': m.get('album') or '',
        'artist_ids': m.get('artist_ids', []),
        'thumbnail': m.get('thumbnail'), 'plays': 0, 'reason': '', 'lane': 'temporal',
        'genre': genres.get(key) or '', 'year': years.get(key)}


def _diversify(items, max_artist, max_album, *, limit=None):
    return artist_variety.select(items, max_artist, max_album, limit=limit)


def _in_band(year, band, lo, hi):
    if year is None:
        return False
    if band == 0:
        return year <= lo
    if band == 1:
        return lo < year <= hi
    return year > hi
