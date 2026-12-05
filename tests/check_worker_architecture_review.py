"""Independent queue integration checks through production HTTP handlers."""
import asyncio
import json
from functools import wraps
from threading import Event

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from yt_playlist.web.app import create_app
from yt_playlist.web.commands import include_commands
from yt_playlist.web.database_reads import DatabaseReadMiddleware
from yt_playlist.web.routes import merge


@pytest.mark.parametrize('open_editor', [True, False])
def test_merge_update_keeps_event_loop_available_while_waiting_for_writer(file_backed_store, open_editor):
    store = file_backed_store
    account = store.accounts.upsert_account('Review', None, True)
    first = store.playlists.upsert_playlist(account, 'review-a', 'First', 1, 'h', 1.)
    second = store.playlists.upsert_playlist(account, 'review-b', 'Second', 1, 'h', 1.)
    track = store.tracks.upsert_track('review-one', 'One', 'Artist', None, 180)
    store.playlists.set_playlist_tracks(first, [track])
    store.playlists.set_playlist_tracks(second, [track])
    ctx = create_app(store, dict, background_work=False).state.ctx
    app = FastAPI()
    app.add_middleware(DatabaseReadMiddleware, store=store)
    router = merge.build(ctx)
    heartbeat, held, released, starved = Event(), Event(), Event(), Event()

    # Keep the writer occupied through receipt and status requests. A callback
    # on the request loop must also run before that writer is released.
    route = next(route for route in router.routes if route.path == '/merge/update')
    endpoint = route.endpoint

    @wraps(endpoint)
    async def observed(*args, **kwargs):
        asyncio.get_running_loop().call_soon(heartbeat.set)
        return await endpoint(*args, **kwargs)

    route.endpoint = observed
    include_commands(app, router, ctx.work)

    def hold_writer():
        held.set()
        if not released.wait(2):
            starved.set()

    async def scenario():
        async with AsyncClient(transport=ASGITransport(app), base_url='http://localhost') as http:
            ids = f'{first},{second}'
            if open_editor:
                assert (await http.get('/merge', params={'ids': ids})).status_code == 200
            holding = ctx.work.submit(hold_writer)
            assert await asyncio.to_thread(held.wait, 5)
            response = await http.post('/merge/update', params={'ids': ids},
                                       data={'field': 'setall', 'value': '0'})
            assert response.status_code == 202
            assert response.headers['location'] == response.json()['status_url']
            status_url = response.json()['status_url']
            pending = await http.get(status_url)
            assert pending.status_code == 202 and pending.json() == {'status': 'pending'}
            recovered = await http.get('/merge/update', params={'ids': ids})
            assert recovered.status_code == 202
            await asyncio.sleep(0)
            assert heartbeat.is_set()
            assert not starved.is_set(), 'Merge update blocked the ASGI event loop on the writer queue'
            released.set()
            await asyncio.wrap_future(holding)
            for _ in range(100):
                saved = await http.get(status_url)
                if saved.status_code != 202:
                    break
                await asyncio.sleep(.01)
            assert saved.status_code == 200 and '0 / 1' in saved.text
            assert saved.headers['cache-control'] == 'no-store'
            draft = store.actions.get_draft(ids)
            assert json.loads(draft.params_json)['excluded'] == ['v:review-one']
            assert '0 / 1' in (await http.get('/merge', params={'ids': ids})).text

    try:
        asyncio.run(scenario())
    finally:
        heartbeat.set()
        released.set()
        ctx.work.coordinator.shutdown()
        assert ctx.work.coordinator.join(5)
        ctx.rec_worker.preparation.close()
