"""Checkpointed, bounded TV continuations through the generated-playlist writer."""
from hashlib import sha224
import json

from yt_playlist.library.tv_launch import PendingTV, rollover
from yt_playlist.library.playlist_snapshot import validate_playlist
from yt_playlist.library.playlist_policy import tv_continuation
from yt_playlist.rec import tv


def _ordered_subsequence(candidate, sequence):
    positions = iter(sequence)
    return all(video in positions for video in candidate)


def _remote_matches_expected(store, playlist_id, remote_videos, before):
    if remote_videos == before:
        return True
    mirror = store.playlists.mirror_state(playlist_id)
    baseline = json.loads(mirror['mirror_baseline']) if mirror and mirror['mirror_baseline'] else None
    if baseline is not None and baseline.get('local_revision') == mirror['local_revision']:
        return False
    confirmed = [item['video_id'] for item in baseline.get('items', ())] if baseline else []
    if confirmed and remote_videos[:len(confirmed)] != confirmed:
        return False
    return _ordered_subsequence(remote_videos, before)


def refill(store, client, account_id, playlist, recipe, token, request_id, items, now, *,
           destination=None, policy='source'):
    """Never replay an uncertain append, mutate an adopted/saved source, or grow beyond 60 videos."""
    receipt_key = f'{playlist.id}:{token}:{request_id}'
    if receipt := store.tv.receipt(receipt_key):
        if receipt.get('pending'):
            # Older requests did not save the provider playlist ID.
            raise PendingTV()
        return receipt['playlist_id'], receipt['stream'], receipt['items']
    rollover_id = 'refill:' + sha224(receipt_key.encode()).hexdigest()
    if store.tv.launch(rollover_id):
        return rollover(store, client, account_id, rollover_id, items, now)
    result = _refill(store, client, account_id, playlist, recipe, token, request_id, items, now, rollover_id,
                     destination=destination, policy=policy)
    pid, stream, confirmed = result
    if pid == playlist.id:
        store.tv.complete_receipt(receipt_key, {'playlist_id': pid, 'stream': stream, 'items': confirmed}, now)
        tv.record_draw(store, confirmed)
    return result


def _refill(store, client, account_id, playlist, recipe, token, request_id, items, now, rollover_id, *,
            destination=None, policy='source'):
    live = (token and token == recipe.get('tv_stream')
            and store.playlists.is_quarantined_playlist(playlist.playlist_scope_id))
    if live:
        previous = recipe.get('tv_refill') or {}
        if previous.get('request_id') == request_id and previous.get('state') == 'complete':
            return playlist.id, token, previous['items']
        if previous.get('state') == 'pending':
            return _confirm(store, client, account_id, playlist, recipe, previous, now)
    if not items:
        raise PendingTV()
    if destination is None:
        destination = [(t['identity_key'], t['video_id']) for t in
                       store.charts.playlist_tracks_detail(playlist.id)] if live else []
    old, additions = tv_continuation(items, destination if live else [], recipe=recipe if live else {}, policy=policy)
    if not live or len(old) + len(additions) > tv.MAX_POOL:
        # Opening a saved video playlist never grants permission to alter it.
        # A long stream rolls to another bounded Generated playlist as needed.
        return rollover(store, client, account_id, rollover_id, items, now)
    before = [t['video_id'] for t in store.charts.playlist_tracks_detail(playlist.id)]
    remote = validate_playlist(client.get_playlist(playlist.provider_playlist_id, limit=None))['tracks']
    if not _remote_matches_expected(store, playlist.id, [t['videoId'] for t in remote], before):
        raise ValueError('This TV playlist changed elsewhere. Reset TV to continue without changing that playlist.')
    checkpoint = {'request_id': request_id, 'state': 'pending', 'items': items,
                  'additions': additions, 'before': before, 'at': now,
                  'key': 'tv-refill:' + sha224(f'{playlist.id}:{token}:{request_id}'.encode()).hexdigest()}
    recipe = {**recipe, 'videos': [*old, *additions], 'tv_refill': checkpoint}
    store.playlist_recipes.set_recipe(playlist.playlist_scope_id, recipe, now)
    return _confirm(store, client, account_id, playlist, recipe, checkpoint, now)


def _confirm(store, client, account_id, playlist, recipe, checkpoint, now):
    key = checkpoint.get('key') or 'tv-refill:' + sha224(
        f"{playlist.id}:{recipe['tv_stream']}:{checkpoint['request_id']}".encode()).hexdigest()
    store.playlists.append_video_tracks_once(playlist.id, checkpoint['additions'], key)
    try:
        outcome = store.playlists.reconcile_mirror(playlist.id, {account_id: client})
    except Exception:
        raise PendingTV() from None
    if outcome not in ('confirmed', 'pending_update'):
        raise PendingTV()
    recipe = {**recipe, 'tv_refill': {
        'request_id': checkpoint['request_id'], 'state': 'complete', 'items': checkpoint['items']}}
    store.playlist_recipes.set_recipe(playlist.playlist_scope_id, recipe, now)
    return playlist.id, recipe['tv_stream'], checkpoint['items']
