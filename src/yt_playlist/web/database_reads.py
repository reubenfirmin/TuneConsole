"""Default every HTTP database read, including captured repositories, to a reader.

Keep this outside the other HTTP middleware so guards and template helpers obey
the same rule as routes. Do not add route exemptions, temporarily disable SQLite
query_only, or retry writes on the application connection. Move a mutation to
Activity or an observation to the FAO capture port instead.
"""
from yt_playlist.core.db_context import RequestRead


class DatabaseReadMiddleware:
    def __init__(self, app, store):
        self.app, self.store = app, store

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or scope.get('path', '').startswith('/static/'):
            return await self.app(scope, receive, send)
        with RequestRead(self.store).entered() as reader:
            async def send_response(message):
                # Streaming transports do not retain readers or file leases
                # while waiting for their next update. A later batch reopens.
                if message['type'] in {'http.response.start', 'http.response.body'}:
                    reader.release()
                await send(message)
            return await self.app(scope, receive, send_response)
