"""Select and bind the account once for each YouTube operation."""
from yt_playlist.core.accounts import select_account_id
from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.controllers.youtube.music import YouTubeMusicAccess


def build_client(cfg, bridge) -> YouTubeMusicAccess:
    return YouTubeMusicAccess.for_bridge(cfg.brand_account_id, bridge)


def account_access(client):
    """Accept an already-bound account or bind an injected provider."""
    if client is None or isinstance(client, YouTubeMusicAccess):
        return client
    return YouTubeMusicAccess(client)


def client_for(store, clients, *, account_id=None, playlist_id=None):
    return AccountAccess(store.accounts, store.playlists, clients).resolve(
        account_id=account_id, playlist_id=playlist_id)


class AccountAccess:
    """Resolve the exact write capability once from account and playlist facts."""
    def __init__(self, accounts, playlists, clients):
        self.accounts, self.playlists, self.clients = accounts, playlists, clients or {}

    def resolve(self, *, account_id=None, playlist_id=None):
        playlist = None
        if playlist_id is not None:
            playlist = self.playlists.get_playlist(playlist_id)
            if playlist is None:
                raise ActionInputError('playlist_missing')
        accounts = self.accounts.get_accounts()
        account_id = select_account_id(playlist=playlist, accounts=accounts, account_id=account_id)
        clients = self.clients() if callable(self.clients) else self.clients
        client = clients.get(account_id)
        if account_id not in {account.id for account in accounts} or client is None:
            raise ActionInputError('account_disconnected')
        return account_id, client


def main_client(store, clients):
    """For optional personal reads: unavailable main means unavailable data."""
    try:
        return client_for(store, clients)[1]
    except ActionInputError:
        return None


def catalog_client(clients):
    """Public metadata reads may use any connected account; never use this for writes or private library reads."""
    clients = clients or {}
    return clients[min(clients)] if clients else None
