"""Capture a video playlist and its prepared artwork on one committed view."""


def playlist_items(reader, pid, *, artwork=True, images=None, images_many=None):
    playlist = reader.playlists.get_playlist(pid)
    recipe = reader.playlist_recipes.get_recipe(playlist.playlist_scope_id) if playlist else None
    if not isinstance(recipe, dict) or recipe.get('media') != 'video':
        return None
    metadata = {t['video_id']: t for t in recipe.get('videos', [])}
    tv_tracks_fn = getattr(reader.charts, 'tv_playlist_tracks', None)
    tracks = tv_tracks_fn(pid) if callable(tv_tracks_fn) else reader.charts.playlist_tracks_detail(pid)
    items = [{**metadata.get(t['video_id'], {}), **t,
        'duration': t.get('duration') or metadata.get(t['video_id'], {}).get('duration', 0),
        'likeStatus': 'LIKE' if t.get('liked') else 'INDIFFERENT'}
        for t in tracks if t.get('video_id') and t.get('available') != 0]
    if artwork:
        names = list({t.get('source_artist') or t['artist'] for t in items})
        if callable(images_many):
            art = images_many(reader, names)
        else:
            art = {name: images(reader, name) for name in names}
        for item in items:
            prepared_images, prepared = art[item.get('source_artist') or item['artist']]
            item.update(artist_art=prepared_images, artist_art_pending=not prepared)
    return playlist, items


def event_item(reader, pid, video_id):
    """Load one playlist item for TV playback event telemetry without scanning the whole playlist."""
    playlist = reader.playlists.get_playlist(pid)
    recipe = reader.playlist_recipes.get_recipe(playlist.playlist_scope_id) if playlist else None
    if not isinstance(recipe, dict) or recipe.get('media') != 'video' or not video_id:
        return None
    metadata = next((t for t in recipe.get('videos', []) if t.get('video_id') == video_id), {})
    basic_fn = getattr(reader.charts, 'playlist_track_basic', None)
    if callable(basic_fn):
        row = basic_fn(pid, video_id)
        if row is None or row.get('available') == 0:
            return playlist, []
        item = {**metadata, **row, 'duration': row.get('duration') or metadata.get('duration', 0)}
        return playlist, [item]
    loaded = playlist_items(reader, pid, artwork=False)
    return loaded
