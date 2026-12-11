"""Deliver local-client play requests to the existing browser player.

No durable queue: a disconnected player cannot confirm a play. A later request
replaces an outstanding one, just as clicking another song replaces playback.
"""
import asyncio
from threading import Lock
from uuid import uuid4


class MusicPlayer:
    def __init__(self):
        self.clients = {}
        self.pending = None
        self._playlists = {}
        self._playback_lock = Lock()

    def connect(self, socket):
        self.clients[socket] = False

    def visible(self, socket, visible):
        if socket in self.clients:
            self.clients[socket] = visible

    def disconnect(self, socket):
        self.clients.pop(socket, None)
        self.playback(socket, None)
        if self.pending and self.pending[0] is socket:
            self._finish({'status': 'unconfirmed', 'reason': 'player_disconnected'})

    def playback(self, socket, playlist_id):
        """Protect the document's selected playlist, including loading and Pause."""
        with self._playback_lock:
            if socket in self.clients and type(playlist_id) is int and playlist_id > 0:
                self._playlists[socket] = playlist_id
            else:
                self._playlists.pop(socket, None)

    def protected_playlists(self):
        with self._playback_lock:
            return set(self._playlists.values())

    def _finish(self, result):
        _, _, future = self.pending
        self.pending = None
        if not future.done():
            future.set_result(result)

    def acknowledge(self, socket, identity, result):
        if self.pending and self.pending[:2] == (socket, identity):
            self._finish(result)

    async def play(self, entries, *, radio_request=None, timeout=35):
        if not self.clients:
            return {'status': 'unavailable', 'reason': 'no_app_player'}
        if self.pending:
            self._finish({'status': 'superseded'})
        socket = next((s for s, visible in reversed(self.clients.items()) if visible), next(reversed(self.clients)))
        identity = uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending = socket, identity, future
        try:
            await socket.send_json({'id': identity, 'entries': entries,
                **({'radio_request': radio_request} if radio_request is not None else {})})
            async with asyncio.timeout(timeout):
                return await future
        except (TimeoutError, OSError, RuntimeError):
            return {'status': 'unconfirmed', 'reason': 'player_did_not_confirm'}
        finally:
            if self.pending and self.pending[2] is future:
                self.pending = None


