"""Recoverable playlist creation for TV launches and continuations."""
import logging
import uuid

from yt_playlist.controllers.youtube.accounts import client_for
from yt_playlist.library.action_claim import claim_action
from yt_playlist.library.playlist_policy import generated_memberships
from yt_playlist.rec import measurement, tv

log = logging.getLogger(__name__)


class PendingTV(Exception):
    """A provider read has not confirmed the previous write yet."""


def _finish(store, state, items, now):
    remote = state['provider_playlist_id']
    playlist = store.playlists.get_playlist_for_account(state['account_id'], remote)
    if playlist is None:
        raise PendingTV()
    pid = playlist.id
    if state['state'] != 'complete':
        tv.record_draw(store, items)
        measurement.record_action(store, 'save', now, playlist_id=pid,
                                  event_id=f'generate:{remote}', generated=True)
        store.tv.complete_launch(state['request_id'], [item['video_id'] for item in items])
    return pid, state['stream'], items


def _recover(store, client, account_id, state, now):
    if state['account_id'] != account_id:
        raise PendingTV()
    remote = state['provider_playlist_id']
    if state['state'] == 'complete' and remote:
        existing = store.playlists.get_playlist_for_account(account_id, remote)
        if existing is not None:
            return existing.id, state['stream'], state['items']
    if remote:
        # Older stopped launches could have a YouTube prefix but no complete
        # local queue. Adopt that identity and fill the missing source slots.
        existing_id = store.youtube.recover_provider_first_playlist(
            client, account_id, remote, state['title'], now)
        local_id = store.playlists.save_import_selection(
            state['title'], [(slot, {**item, 'videoId': item['video_id']})
                             for slot, item in enumerate(state['items'])],
            new_slots=set(range(len(state['items']))), account_id=account_id,
            creation_key='tv:' + state['request_id'], now=state['created_at'],
            existing_id=existing_id)
        store.playlists.set_playlist_provenance(
            remote, origin='tuneconsole', adopted=False, account_id=account_id)
        store.playlists.set_playlist_group(remote, 'Generated', account_id=account_id)
    else:
        local_id = store.playlists.create_video_playlist(
            state['title'], state['items'], generated=True, account_id=account_id,
            creation_key='tv:' + state['request_id'], now=state['created_at'])
    playlist = store.playlists.get_playlist(local_id)
    if store.playlist_recipes.get_recipe(playlist.playlist_scope_id) is None:
        store.playlist_recipes.set_recipe(playlist.playlist_scope_id, {
            'lane': 'tv', 'media': 'video', 'max_minutes': state['max_minutes'],
            'videos': state['items'], 'tv_stream': state['stream']}, now)
    if state['state'] == 'complete':
        return local_id, state['stream'], state['items']
    try:
        outcome = store.youtube.reconcile_mirror(local_id, {account_id: client})
    except Exception:
        log.debug('TV playlist mirror pending: %s', state['request_id'], exc_info=True)
        raise PendingTV() from None
    remote = store.playlists.get_playlist(local_id).provider_playlist_id
    if outcome == 'pending_create' and remote:
        # Newly created YouTube playlists can briefly 404 before indexing.
        # Hand membership off one-way to the extension without stalling launch.
        try:
            if not store.youtube.publish_membership(local_id, {account_id: client}):
                raise PendingTV()
        except PendingTV:
            raise
        except Exception:
            log.debug('TV playlist membership dispatch pending: %s', state['request_id'], exc_info=True)
            raise PendingTV() from None
    elif outcome not in ('confirmed', 'pending_update') or not remote:
        raise PendingTV()
    store.tv.save_launch(state['request_id'], destination=(remote, state['title']))
    return _finish(store, store.tv.launch(state['request_id']), state['items'], now)


def start(store, clients, request_id, items, now):
    # The OS claim also covers a late original request in another app process.
    # Its durable SQL intent survives losing that process and its response.
    with claim_action(store, 'tv-launch:' + request_id, operation='TV launch'):
        if state := store.tv.launch(request_id):
            # A disconnected owner cannot fall back to the current main account.
            if state['account_id'] is None:
                raise PendingTV()
            account_id, client = client_for(store, clients, account_id=state['account_id'])
            pid, stream, _items = _recover(store, client, account_id, state, now)
        else:
            account_id, client = client_for(store, clients)
            pid, stream, _items = _create(store, client, account_id, request_id, items, now, current=True)
        return pid, stream


def rollover(store, client, account_id, request_id, items, now):
    with claim_action(store, 'tv-launch:' + request_id, operation='TV continuation'):
        if state := store.tv.launch(request_id):
            return _recover(store, client, account_id, state, now)
        return _create(store, client, account_id, request_id, items, now, current=False)


def _create(store, client, account_id, request_id, items, now, *, current):
    maximum, stream = tv.max_minutes(store), uuid.uuid4().hex
    limit = float('inf') if maximum is None else maximum * 60
    items = generated_memberships(items, maximum=limit)
    if not items:
        raise PendingTV()
    if not store.tv.begin_launch(request_id, account_id, stream, maximum, items, now, current=current):
        return _recover(store, client, account_id, store.tv.launch(request_id), now)
    return _recover(store, client, account_id, store.tv.launch(request_id), now)
