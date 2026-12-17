"""Keep full fetched album track lists for measured listening coverage."""
from yt_playlist.util.thumbnails import best_thumb
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.core.album_aliases import shareable_album_tracks
from yt_playlist.util.music_catalog import release_year, source_fields
from yt_playlist.util.navigation import artist_url
from yt_playlist.repos.artist_catalog import lookup as artist_id
from yt_playlist.repos import album_catalog


def registered_album(store, browse):
    """Present a tagged album from its ordinary catalog row and tracklist."""
    row = album_catalog.local_album(store.conn, browse)
    if row is None:
        return None
    table = store.charts.album_tracks_detail(browse)
    return dict(title=row['title'], artist=row['artist'], tracks=table,
                year=row['year'] or next((track['year'] for track in table if track.get('year')), None),
                artist_href=artist_url(artist_id(store.conn, row['artist'])),
                play_request={'kind': 'album', 'id': row['id']})


def response_completeness(album):
    tracks = (album or {}).get('tracks') or []
    advertised = (album or {}).get('trackCount')
    expected = int(str(advertised).replace(',', '')) if str(advertised).replace(',', '').isdigit() else None
    complete = bool(tracks) and all(isinstance(t, dict) for t in tracks) and (
        not album.get('continuations') and not album.get('continuation') and
        (advertised is None or expected == len(tracks)))
    return complete, expected


def remember_album(store, browse_id, album, fallback=None):
    """Retain fetched occurrences; publish only a complete response."""
    fallback = fallback or {}
    tracks = (album or {}).get("tracks") or []
    if not album or not all(isinstance(t,dict) for t in tracks):
        return
    complete, expected = response_completeness(album)
    def artists(value):
        return ", ".join(a.get("name", "") for a in value.get("artists", []) or [] if a.get("name"))

    artist = artists(album) or fallback.get("artist") or ""
    title = album.get("title") or fallback.get("title")
    if not title or not artist:
        return
    def positive(value):
        return int(value) if str(value).isdigit() and int(value)>0 else None

    try:
        video_ids = [track["videoId"] for track in shareable_album_tracks(album)]
    except ValueError:
        video_ids = None
    entries = []
    for track in tracks:
        captured = dict(disc_number=positive(track.get('discNumber',track.get('disc_number'))),
                        track_number=positive(track.get('trackNumber',track.get('track_number'))))
        if track.get('title'):
            captured['entry_id'] = store.tracks.observe_track_entry(
                track.get('videoId'),track['title'],artists(track) or artist,
                **source_fields({**track, 'album': {'name': title, 'id': browse_id},
                                 **({'year': album['year'], 'year_source': 'get_album.year'}
                                    if release_year(album.get('year')) else {}),
                                 'artists': track.get('artists') or album.get('artists')}),
                thumbnail=best_thumb(track.get('thumbnails')) or best_thumb(album.get('thumbnails')))
        else:
            captured.update(raw_source_ref=track.get('videoId'),captured_credit=artists(track) or None,unavailable=True)
        entries.append(captured)
    _publish_album(store, browse_id, album, fallback, title, artist, entries, complete, expected, video_ids)


@finalizer
def _publish_album(store, browse_id, album, fallback, title, artist, entries, complete, expected, video_ids):
    # Matching individual recordings happens before this finalizer. Keep proof
    # acceptance and the full cache publication together so an older response
    # cannot overwrite the shared release after reconciliation.
    with store._lock:
        if complete and not store.collection.observe_album_representation(browse_id, album):
            return
        if not complete:
            store.collection.cache_partial_album(browse_id,title,artist,
                best_thumb(album.get('thumbnails')) or fallback.get('thumbnail'),entries,expected_count=expected)
            return
        store.collection.cache_album_tracklist(
            browse_id, title, artist, best_thumb(album.get("thumbnails")) or fallback.get("thumbnail"), [],
            video_ids=video_ids,entries=entries,credits=album.get('artists'),
            year=album.get('year'),album_type=album.get('type'), audio_playlist_id=album.get('audioPlaylistId'))
