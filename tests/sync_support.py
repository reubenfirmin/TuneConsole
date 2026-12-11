"""Test helpers for driving library synchronization through sync_composition."""
from yt_playlist.composition.sync_composition import synchronization
from yt_playlist.controllers.library_synchronization import (
    _complete_rating_context, _first_playlist_order, _is_auth_error,
)


def sync_all(store, clients, now, **options):
    return synchronization(store).run(clients, now, **options)


def sync_identity(store, account_id, client, now, on_progress=None, label=None,
                  on_auth_expired=None, on_auth_ok=None, **options):
    return synchronization(store).identity(
        account_id, client, now, on_progress=on_progress, label=label,
        on_auth_expired=on_auth_expired, on_auth_ok=on_auth_ok, **options)


def refresh_playlist(store, account_id, client, provider_playlist_id, title, now, **options):
    return synchronization(store).refresh(
        account_id, client, provider_playlist_id, title, now, **options)


def _sync_saved_albums(store, clients, on_progress, **options):
    return synchronization(store).saved_albums(clients, on_progress, **options)


def _materialize_album_tracks(store, clients, saved, on_progress):
    return synchronization(store).album_tracks(clients, saved, on_progress)
