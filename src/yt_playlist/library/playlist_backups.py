"""Publish complete, durable playlist backups before any destructive operation."""
import json
from types import SimpleNamespace

from yt_playlist.library.cleanup_analysis import SYSTEM_PLAYLIST_IDS
from yt_playlist.library.playlist_snapshot import validate_playlist
from yt_playlist.util.matching import track_artist
from yt_playlist.util.retry import with_retry


def backup_playlist_local(store, playlist_id, now) -> str:
    """Capture a complete local playlist backup without making provider network calls."""
    pl = store.playlists.get_playlist(playlist_id)
    if pl is None:
        raise ValueError("playlist no longer exists")
    if pl.provider_playlist_id in SYSTEM_PLAYLIST_IDS:
        raise ValueError(f"“{pl.title}” is a system playlist and can't be deleted")
    saved = store.playlists.device_playlist(playlist_id)
    if saved is None:
        raise ValueError('The complete saved playlist is unavailable for backup')
    scope = pl.playlist_scope_id
    provenance = store.playlists.playlist_provenance(scope)
    group = store.playlists.get_playlist_groups().get(scope)
    state = store.playlists.mirror_state(playlist_id)
    handles = {}
    if state and state['mirror_baseline']:
        baseline = json.loads(state['mirror_baseline'])
        handles = {item['local_id']: item.get('handle') for item in baseline.get('items', [])
                   if item.get('local_id') is not None}
    tracks = [
        {
            'video_id': entry['primary_video_id'],
            'set_video_id': handles.get(entry['id']),
            'position': pos,
            'title': entry.get('title'),
            'artist': entry.get('artist') or '',
            'duration_s': entry.get('duration_s'),
        }
        for pos, entry in enumerate(saved['entries'])
        if entry.get('primary_video_id')
    ]
    projected = {item['local_id']: item for item in store.playlists.transfer_projection(playlist_id)[0]}
    projected.update({entry['id']: {'local_id': entry['id'], 'video_id': entry['primary_video_id']}
                      for entry in saved['entries'] if entry.get('primary_video_id')})
    local_projection = [projected[entry['id']] for entry in saved['entries'] if entry['id'] in projected]
    return store.playlist_backups.capture({
        'snapshot_version': 3,
        'playlist_id': playlist_id,
        'ytm_playlist_id': pl.provider_playlist_id,
        'identity_id': pl.account_id,
        'title': saved['title'],
        'tracks': tracks,
        'description': provenance.get('description'),
        'captured_at': now,
        'local_playlist': saved,
        'local_projection': local_projection,
        'group': group,
        'provenance': provenance,
        'recipe': store.playlist_recipes.get_recipe(scope),
    })


def backup_playlist(store, playlist_id, now, client, *, snapshot=None) -> str:
    """Publish the saved playlist and its complete remote mirror before deletion.

    A caller that already verified a complete source may pass that exact snapshot, so the
    recovery artifact and the copy-before-delete gate describe the same remote contents.
    """
    pl = store.playlists.get_playlist(playlist_id)
    if pl is None:
        raise ValueError("playlist no longer exists")
    if pl.provider_playlist_id in SYSTEM_PLAYLIST_IDS:
        raise ValueError(f"“{pl.title}” is a system playlist and can't be deleted")
    if pl.provider_playlist_id is None:
        saved = store.playlists.device_playlist(playlist_id)
        if saved is None or len(saved['entries']) != pl.track_count:
            raise ValueError('The complete saved playlist is unavailable for backup')
        scope = pl.playlist_scope_id
        return store.playlist_backups.capture({
            'snapshot_version': 3, 'playlist_id': playlist_id, 'ytm_playlist_id': None,
            'identity_id': pl.account_id, 'title': saved['title'], 'captured_at': now,
            'local_playlist': saved, 'group': store.playlists.get_playlist_groups().get(scope),
            'provenance': store.playlists.playlist_provenance(scope),
            'recipe': store.playlist_recipes.get_recipe(scope),
        })
    detail = validate_playlist(with_retry(lambda: client.get_playlist(pl.provider_playlist_id, limit=None))
                               if snapshot is None else snapshot)
    return _capture_backup(store,pl,now,detail)


def backup_remote_playlist(store,account_id,ytm,title,now,snapshot, *, files=None):
    """Retain a recovery target even when its local membership has been retired."""
    pl = next((item for item in store.playlists.get_playlists()
               if item.account_id==account_id and item.provider_playlist_id==ytm),None)
    if pl is None:
        pl = SimpleNamespace(id=None,account_id=account_id,provider_playlist_id=ytm,title=title or ytm)
    return _capture_backup(store,pl,now,validate_playlist(snapshot), files=files)


def backup_payload(pl, now, detail, group, provenance):
    playlist_id = pl.id
    ytm = pl.provider_playlist_id
    # central guard: every delete path backs up first, so refusing here keeps undeletable
    # system playlists (Liked Music, Episodes for Later) from ever being targeted.
    if ytm in SYSTEM_PLAYLIST_IDS:
        raise ValueError(f"“{pl.title}” is a system playlist and can't be deleted")
    tracks = [{"video_id": t["videoId"], "set_video_id": t.get("setVideoId"),
               "position": pos, "title": t.get("title"), "artist": track_artist(t),
               "duration_s": t.get("duration_seconds"), "remote": t}
              for pos, t in enumerate(detail["tracks"])]
    # Backup-v2 is a saved external format. Its field names stay stable while
    # the local model and SQL use account/provider playlist vocabulary.
    return {"playlist_id": playlist_id, "ytm_playlist_id": ytm, "identity_id": pl.account_id,
               "title": detail.get("title") or pl.title, "tracks": tracks,
               "description": detail.get("description"), "captured_at": now,
               "snapshot_version": 2, "group": group, "provenance": provenance}


def _capture_backup(store, pl, now, detail, *, files=None):
    remote = pl.provider_playlist_id
    scope = getattr(pl, 'playlist_scope_id', remote)
    payload = backup_payload(pl, now, detail, store.playlists.get_playlist_groups().get(scope),
                             store.playlists.playlist_provenance(scope))
    if pl.id is not None and (saved := store.playlists.device_playlist(pl.id)) is not None:
        projected = {item['local_id']: item for item in store.playlists.transfer_projection(pl.id)[0]}
        # A saved upload remains the same occurrence if it is currently unavailable.
        # Live playback eligibility must not turn it into an extra song during Undo.
        projected.update({entry['id']: {'local_id': entry['id'], 'video_id': entry['primary_video_id']}
                          for entry in saved['entries'] if entry['primary_video_id']})
        payload.update(snapshot_version=3, local_playlist=saved,
                       local_projection=[projected[entry['id']] for entry in saved['entries']
                                         if entry['id'] in projected],
                       recipe=store.playlist_recipes.get_recipe(scope))
    return store.playlist_backups.capture(payload, files=files)

