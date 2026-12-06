"""Measure collection preparation separately from complete page rendering."""
from contextlib import closing
from functools import wraps
import json
from time import perf_counter

import fastapi.routing as fastapi_routing
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
import pytest

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.controllers.collection import Collection
from yt_playlist.controllers.collection_commands import CollectionCommands
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.library.local_music import LocalMusic
from yt_playlist.providers import genres
from yt_playlist.repos.collection import CollectionRepo
from yt_playlist.web.app import create_app
from yt_playlist.web.context import Ctx


def test_library_navigation_server_stages(monkeypatch):
    report = {'scope': 'Private actual library; controlled providers; no audio; no CPU profiler',
              'requests': []}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed private actual-library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
    monkeypatch.setattr(genres, 'configure', lambda *args, **kwargs: None)
    try:
        with closing((store := Store(path)).conn):
            store.init_schema()
            clients = {account.id: FakeClient() for account in store.accounts.get_accounts()}
            app = create_app(store, lambda: clients, background_work=False)
            templates = app.state.ctx.templates
            original = templates.TemplateResponse
            renders = []
            stages = []

            def measure(owner, name):
                target = getattr(owner, name)

                @wraps(target)
                def measured(*args, **kwargs):
                    started = perf_counter()
                    try:
                        return target(*args, **kwargs)
                    finally:
                        stages.append({'name': owner.__name__ + '.' + name,
                                       'seconds': perf_counter() - started})

                monkeypatch.setattr(owner, name, measured)

            for owner, names in ((CollectionRepo, ('collection_albums', 'collection_artists')),
                                 (Collection, ('collection_albums', 'collection_artists')),
                                 (CollectionCommands, ('albums', 'artists')),
                                 (Ctx, ('collection_commands',))):
                for name in names:
                    measure(owner, name)
            handlers = {context.dependant.call for context in iter_route_contexts(app.routes)
                        if getattr(context.original_route, 'path', '') in ('/playlists', '/albums', '/artists')}
            original_threadpool = fastapi_routing.run_in_threadpool

            async def timed_threadpool(function, *args, **kwargs):
                if function not in handlers:
                    return await original_threadpool(function, *args, **kwargs)

                def handler():
                    started = perf_counter()
                    try:
                        return function(*args, **kwargs)
                    finally:
                        stages.append({'name': 'route handler', 'seconds': perf_counter() - started})

                return await original_threadpool(handler)

            monkeypatch.setattr(fastapi_routing, 'run_in_threadpool', timed_threadpool)

            def render(*args, **kwargs):
                started = perf_counter()
                response = original(*args, **kwargs)
                renders.append({'template': response.template.name,
                                'seconds': perf_counter() - started})
                return response

            monkeypatch.setattr(templates, 'TemplateResponse', render)
            with TestClient(app, base_url='http://127.0.0.1') as client:
                for route, rows in (('/playlists', None), ('/albums', 'albums'), ('/artists', 'artists')):
                    renders.clear()
                    stages.clear()
                    started = perf_counter()
                    response = client.get(route)
                    report['requests'].append({'path': route, 'status': response.status_code,
                        'seconds': perf_counter() - started, 'response_bytes': len(response.content),
                        'rows': len(response.context[rows]) if rows else None,
                        'rendering': list(renders), 'stages': list(stages)})
                    assert response.status_code == 200
    finally:
        report_file('navigation-server-stages.json').write_text(json.dumps(report, indent=2) + '\n')
