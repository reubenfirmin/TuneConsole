"""Simulate the backend's playback stream in tests with controlled player state."""
import json


def mock_playback(page, state):
    sockets = set()

    def push():
        current = state() if callable(state) else state
        for socket in tuple(sockets):
            if current is None:
                socket.close(code=1001, reason='Disconnected')
            else:
                socket.send(json.dumps({'type': 'playback', 'state': current}))

    def connected(socket):
        sockets.add(socket)
        socket.on_close(lambda code, reason: sockets.discard(socket))
        push()

    page.route_web_socket('**/live/ws', connected)
    return push
