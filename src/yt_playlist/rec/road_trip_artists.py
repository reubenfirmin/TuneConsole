"""Use recording credits or exact provider references for selected artists."""
from yt_playlist.core.road_trip_contract import parse_youtube_artist_choice


def recipe_inputs(recipe):
    refs = recipe.get('artist_refs')
    broad = list(recipe.get('broad_genres') or [])
    if not refs:
        return {'artists': list(recipe.get('artists') or []), 'genres': list(recipe.get('genres') or []),
                'broad_genres': broad}
    return {'artists': list(refs), 'artist_refs': refs, 'genres': list(recipe.get('genres') or []),
            'broad_genres': broad}


def artist_item(key, refs):
    if key.startswith('@artist:') and key in refs:
        ref = refs[key]
        if not ref.get('browse_id'):
            return None
        return {'kind': 'artist', 'name': ref['name'], 'browse_id': ref['browse_id'], 'artist_key': key}
    if key in refs:
        ref = refs[key]
        item = {'kind': 'artist', 'name': ref.get('name') or key, 'artist_key': key}
        if ref.get('browse_id'):
            item['browse_id'] = ref['browse_id']
        return item
    if parsed := parse_youtube_artist_choice(key):
        browse_id, name = parsed
        return {'kind': 'artist', 'name': name, 'browse_id': browse_id, 'artist_key': key}
    return {'kind': 'artist', 'name': key}


def selected_artist(row, artists, refs, *, include_origin=False):
    """Return the selected artist key for a track, including a legacy or provisional choice."""
    credits = row.get('artist_ids') or ()
    browse = row.get('artist_browse_id')
    name = (row.get('artist') or '').strip().casefold()
    origin = (row.get('input') or '').strip().casefold() if include_origin else None
    for key in artists:
        tokens = {key}
        if key.startswith('@artist:') and (raw_id := key.split(':', 1)[1]).isdigit():
            tokens.add(int(raw_id))
        if key in refs:
            ref = refs[key]
            ref_browse = ref.get('browse_id')
            if any(credit in tokens for credit in credits) or (browse and ref_browse and browse == ref_browse):
                return key
            if not key.startswith('@artist:') and (not browse or not ref_browse):
                if (ref.get('name') or key).strip().casefold() in (name, origin):
                    return key
        elif parsed := parse_youtube_artist_choice(key):
            yt_browse, yt_name = parsed
            if (browse and browse == yt_browse) or (not browse and yt_name.strip().casefold() in (name, origin)):
                return key
        elif key and key.strip().casefold() in (name, origin):
            return key
    return None
