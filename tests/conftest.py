import importlib.abc
import importlib.util
import inspect
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from contextlib import ExitStack

import pytest
from starlette.testclient import TestClient as _StarletteTestClient
from tests.audio_model_support import disable_models

# Host validation rejects non-loopback hosts on all HTTP requests (#2251). Default
# Starlette's bare TestClient(app) to loopback while keeping explicit base_url values untouched.
_orig_testclient_init = _StarletteTestClient.__init__
_orig_testclient_enter = _StarletteTestClient.__enter__
_orig_testclient_exit = _StarletteTestClient.__exit__
_tracked_clients = []


def _loopback_testclient_init(self, app, base_url="http://127.0.0.1", *args, **kwargs):
    self._lifespan_active = False
    result = _orig_testclient_init(self, app, base_url=base_url, *args, **kwargs)
    state = getattr(app, 'state', None)
    ctx = getattr(state, 'ctx', None) if state is not None else None
    work = getattr(ctx, 'work', None) if ctx is not None else None
    if work is not None:
        _tracked_clients.append((self, work))
    return result


def _tracked_testclient_enter(self):
    result = _orig_testclient_enter(self)
    self._lifespan_active = True
    return result


def _tracked_testclient_exit(self, *args):
    try:
        return _orig_testclient_exit(self, *args)
    finally:
        self._lifespan_active = False


def drain_created_clients(*, timeout=5.0):
    """Stop coordinator workers for TestClients created without an active lifespan."""
    remaining = []
    works = []
    for client, work in _tracked_clients:
        if getattr(client, '_lifespan_active', False):
            remaining.append((client, work))
        else:
            works.append(work)
    _tracked_clients[:] = remaining
    for work in works:
        work.close_admission('shutdown')
        work.coordinator.shutdown()
    for work in works:
        work.wait(timeout)
        work.coordinator.join(timeout)


_StarletteTestClient.__init__ = _loopback_testclient_init
_StarletteTestClient.__enter__ = _tracked_testclient_enter
_StarletteTestClient.__exit__ = _tracked_testclient_exit
from tests.genre_catalog_support import use_shipped_catalog
from tests.store_fixture_support import bounded_consumer_schema, consumer_schema, initialize_consumer, native_sql_calls
from yt_playlist.composition.store import Store


@pytest.fixture(scope='session', autouse=True)
def _cache_fastapi_dependants():
    """Reuse immutable FastAPI parameter/Dependant analysis across per-test create_app() calls.

    Every route closure built inside build_all(ctx) shares the same function
    __code__, annotations and defaults; only the bound closure object (`call`)
    changes. Caching parameterless-dependency analysis avoids re-running
    Pydantic TypeAdapter schema generation ~350 times per test app.
    """
    from fastapi import routing as fa_routing
    from fastapi.dependencies import utils as dep_utils
    from fastapi.dependencies.models import Dependant

    orig_get_dep = dep_utils.get_dependant
    cache = {}

    def _clone_dependant(cached, call):
        dep = Dependant(
            path_params=list(cached.path_params),
            query_params=list(cached.query_params),
            header_params=list(cached.header_params),
            cookie_params=list(cached.cookie_params),
            body_params=list(cached.body_params),
            dependencies=[_clone_dependant(sub, sub.call) for sub in cached.dependencies],
            name=cached.name,
            call=call,
            request_param_name=cached.request_param_name,
            websocket_param_name=cached.websocket_param_name,
            http_connection_param_name=cached.http_connection_param_name,
            response_param_name=cached.response_param_name,
            background_tasks_param_name=cached.background_tasks_param_name,
            security_scopes_param_name=cached.security_scopes_param_name,
            own_oauth_scopes=list(cached.own_oauth_scopes) if cached.own_oauth_scopes else None,
            parent_oauth_scopes=list(cached.parent_oauth_scopes) if cached.parent_oauth_scopes else None,
            use_cache=cached.use_cache,
            path=cached.path,
            scope=cached.scope,
        )
        dep.__dict__['is_gen_callable'] = cached.is_gen_callable
        dep.__dict__['is_async_gen_callable'] = cached.is_async_gen_callable
        dep.__dict__['is_coroutine_callable'] = cached.is_coroutine_callable
        dep.__dict__['_is_security_scheme'] = cached._is_security_scheme
        return dep

    def _cacheable_subs(dep):
        for sub in dep.dependencies:
            if getattr(sub.call, '__closure__', None) is not None:
                return False
            if not _cacheable_subs(sub):
                return False
            _ = (sub.is_gen_callable, sub.is_async_gen_callable,
                 sub.is_coroutine_callable, sub._is_security_scheme)
        return True

    def cached_get_dependant(*, path, call, name=None, use_cache=True, scope=None, **kwargs):
        code = getattr(call, '__code__', None)
        if code is not None and name is None and not kwargs:
            defaults = getattr(call, '__defaults__', None)
            kwdefaults = getattr(call, '__kwdefaults__', None)
            ann = getattr(call, '__annotations__', None)
            try:
                key = (
                    path,
                    code,
                    tuple(sorted(ann.items())) if ann else None,
                    tuple(repr(d) for d in defaults) if defaults else None,
                    tuple(sorted((k, repr(v)) for k, v in kwdefaults.items())) if kwdefaults else None,
                    use_cache,
                    scope,
                )
                cached = cache.get(key)
            except TypeError:
                cached = None
                key = None
            if cached is not None:
                return _clone_dependant(cached, call)
            res = orig_get_dep(path=path, call=call, name=name, use_cache=use_cache, scope=scope, **kwargs)
            if key is not None and _cacheable_subs(res):
                # Prime code-only cached properties and snapshot BEFORE FastAPI
                # appends router-level dependencies onto `res` in-place.
                _ = (res.is_gen_callable, res.is_async_gen_callable,
                     res.is_coroutine_callable, res._is_security_scheme)
                cache[key] = _clone_dependant(res, None)
            return res
        return orig_get_dep(path=path, call=call, name=name, use_cache=use_cache, scope=scope, **kwargs)

    dep_utils.get_dependant = cached_get_dependant
    fa_routing.get_dependant = cached_get_dependant
    try:
        yield
    finally:
        dep_utils.get_dependant = orig_get_dep
        fa_routing.get_dependant = orig_get_dep


@pytest.fixture
def gpg_home():
    # Unix agent sockets must fit sun_path even when pytest's fixture root is
    # beneath a long checkout/report path. Own only this unique agent and home.
    with TemporaryDirectory(prefix='tc-gpg-', dir='/tmp') as directory:
        try:
            yield Path(directory)
        finally:
            if shutil.which('gpgconf'):
                subprocess.run(['gpgconf', '--homedir', directory, '--kill', 'gpg-agent'],
                               capture_output=True, timeout=10)


# A sync Playwright driver owns a running asyncio loop until its fixture ends.
# Apply the same lifetime to every browser test, including packaged tests outside
# tests/browser/, so mixed runs can return to asyncio.run() in later modules.
def browser_fixture_scope(*, fixture_name, config):
    return "session" if config.getoption("markexpr") == "browser" else "module"


if importlib.util.find_spec("pytest_playwright") is not None:
    from pytest_playwright import pytest_playwright as browser_fixtures

    playwright = pytest.fixture(scope=browser_fixture_scope)(inspect.unwrap(browser_fixtures.playwright))
    browser_type = pytest.fixture(scope=browser_fixture_scope)(inspect.unwrap(browser_fixtures.browser_type))
    launch_browser = pytest.fixture(scope=browser_fixture_scope)(inspect.unwrap(browser_fixtures.launch_browser))
    browser = pytest.fixture(scope=browser_fixture_scope)(inspect.unwrap(browser_fixtures.browser))
    browser_context_args = pytest.fixture(scope=browser_fixture_scope)(inspect.unwrap(browser_fixtures.browser_context_args))


@pytest.fixture(scope='session', autouse=True)
def session_isolated_app_home(tmp_path_factory):
    """Keep module/session-scoped fixtures out of the user's app data."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("YT_PLAYLIST_HOME", str(tmp_path_factory.mktemp("session-app-home")))
        patch.setenv('YT_PLAYLIST_AUDIO_VIBES', '0')
        patch.delenv('DEEPSEEK_API_KEY', raising=False)
        yield


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item, nextitem):
    # Drain background coordinators for TestClients created without lifespan
    # before Store/app-home teardown removes their database or workspace, while
    # letting lifespan-managed clients shut down cleanly during fixture teardown.
    drain_created_clients()
    try:
        return (yield)
    finally:
        drain_created_clients()


@pytest.fixture(autouse=True)
def isolated_app_home(tmp_path, monkeypatch):
    """Backups, action locks and settings must never touch the user's app data."""
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path / "app-home"))
    # A developer's opt-in .env.local must not enable automatic audio in other tests.
    monkeypatch.setenv('YT_PLAYLIST_AUDIO_VIBES', '0')
    disable_models(monkeypatch)
    # A developer's paid provider key must never turn an ordinary test into a billable call.
    monkeypatch.delenv('DEEPSEEK_API_KEY', raising=False)


_SYNC_PATCH_MODULES = frozenset({'yt_playlist.web.app', 'yt_playlist.web.background_jobs'})
_active_sync_monkeypatch = None
_session_jinja_bytecode_cache = None


def _get_session_jinja_bytecode_cache():
    global _session_jinja_bytecode_cache
    if _session_jinja_bytecode_cache is None:
        import jinja2

        class _MemoryBytecodeCache(jinja2.BytecodeCache):
            def __init__(self):
                self._entries = {}

            def load_bytecode(self, bucket):
                data = self._entries.get((bucket.key, bucket.checksum))
                if data is not None:
                    bucket.bytecode_from_string(data)

            def dump_bytecode(self, bucket):
                if len(self._entries) > 1024:
                    self._entries.clear()
                self._entries[(bucket.key, bucket.checksum)] = bucket.bytecode_to_string()

            def clear(self):
                self._entries.clear()

        _session_jinja_bytecode_cache = _MemoryBytecodeCache()
    return _session_jinja_bytecode_cache


def _patch_periodic_sync_module(monkeypatch, name, module):
    if name == 'yt_playlist.web.app':
        monkeypatch.setattr(module, 'BACKGROUND_WORK', False)
        base_templates = module.Jinja2Templates
        if not getattr(base_templates, '_tc_session_cached', False):
            cache = _get_session_jinja_bytecode_cache()

            def cached_templates(*args, **kwargs):
                result = base_templates(*args, **kwargs)
                if result.env.bytecode_cache is None:
                    result.env.bytecode_cache = cache
                return result

            cached_templates._tc_session_cached = True
            monkeypatch.setattr(module, 'Jinja2Templates', cached_templates)
    elif name == 'yt_playlist.web.background_jobs':
        monkeypatch.setattr(module.BackgroundJobs, '_sync', lambda *args, **kwargs: None)


class _LazyPeriodicSyncFinder(importlib.abc.MetaPathFinder):
    """Apply disable_periodic_library_sync on first import without eagerly loading web modules."""

    def find_spec(self, fullname, path, target=None):
        if fullname not in _SYNC_PATCH_MODULES:
            return None
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, 'find_spec'):
                continue
            spec = finder.find_spec(fullname, path, target)
            if spec is not None and spec.loader is not None and hasattr(spec.loader, 'exec_module'):
                loader = spec.loader
                original_exec = loader.exec_module

                def exec_module(module, _exec=original_exec, _name=fullname):
                    _exec(module)
                    if _active_sync_monkeypatch is not None:
                        _patch_periodic_sync_module(_active_sync_monkeypatch, _name, module)

                loader.exec_module = exec_module
                return spec
        return None


if not any(isinstance(finder, _LazyPeriodicSyncFinder) for finder in sys.meta_path):
    sys.meta_path.insert(0, _LazyPeriodicSyncFinder())


@pytest.fixture(autouse=True)
def disable_periodic_library_sync(monkeypatch):
    """Tests drive sync/update checks explicitly, without periodic jobs leaking into later tests."""
    global _active_sync_monkeypatch
    pending = False
    for name in _SYNC_PATCH_MODULES:
        module = sys.modules.get(name)
        if module is not None:
            _patch_periodic_sync_module(monkeypatch, name, module)
        else:
            pending = True
    if not pending:
        yield
        return
    previous = _active_sync_monkeypatch
    _active_sync_monkeypatch = monkeypatch
    try:
        yield
    finally:
        _active_sync_monkeypatch = previous


@pytest.fixture(scope="session")
def _pristine_current_schema():
    """Read-only shipped SQL below tests of application consumers.

    Fresh-bootstrap and historical-upgrade tests construct their own Stores.
    Every consumer still owns a new connection, file namespace and revision
    guards. Startup admission belongs to tests that call it themselves.
    """
    with consumer_schema() as template:
        yield template


@pytest.fixture(scope="session")
def _pristine_empty_schema():
    """Shared session-scoped empty-genre schema with revision guards."""
    with bounded_consumer_schema(()) as template:
        yield template


@pytest.fixture(scope="session")
def _pristine_empty_schema_unguarded():
    """Shared session-scoped empty-genre schema without revision guards."""
    with bounded_consumer_schema((), snapshot_guards=False) as template:
        yield template


@pytest.fixture
def memory_store(_pristine_current_schema):
    s = Store(":memory:")
    try:
        initialize_consumer(s, _pristine_current_schema)
        yield s
    finally:
        s.conn.close()


@pytest.fixture
def store(_pristine_current_schema, request):
    with TemporaryDirectory(prefix='tc-store-') as root:
        s = Store(Path(root) / 'store.db')
        try:
            # Private disposable WAL store reuses the production reader pool
            # without per-read :memory: sqlite3.backup() copies or host fsyncs.
            s.conn.execute('PRAGMA synchronous=OFF')
            initialize_consumer(s, _pristine_current_schema)
            if 'genre_pools' in request.fixturenames:
                # The DJ account and session fixtures must be added after cloning:
                # restoring from genre_pools itself would erase their SQL state.
                s._fixture_genre_pools = request.getfixturevalue('radio_genre_template').restore(s)
            if 'poc' in request.fixturenames:
                # Restore before downstream fixtures add accounts or custom seeds.
                if 'genre_pools' in request.fixturenames:
                    from tests.radio_session_support import seed_pool

                    s._fixture_radio_pool = seed_pool(s)
                else:
                    s._fixture_radio_pool = request.getfixturevalue('radio_catalog_template').restore(s)
            if 'radio_ui' in request.fixturenames or 'radio_ui_routes' in request.fixturenames:
                request.getfixturevalue('radio_browser_template').restore(s)
            yield s
        finally:
            s.conn.close()


@pytest.fixture(scope='session')
def stored_fresh_template(_pristine_current_schema, tmp_path_factory):
    from tests.prepared_fixture_support import prepared_template
    from tests.rec.test_stored_fresh import seed_stored_fresh
    from tests.store_fixture_support import use_native_sql_calls

    def seed(source):
        with pytest.MonkeyPatch.context() as patch:
            use_native_sql_calls(patch)
            return seed_stored_fresh(source)

    database = tmp_path_factory.mktemp('stored-fresh') / 'source.db'
    with prepared_template(_pristine_current_schema, seed, database=database) as template:
        yield template


@pytest.fixture(scope='session')
def stored_radio_template(stored_fresh_template, tmp_path_factory):
    from tests.prepared_fixture_support import capture_template
    from tests.rec.test_stored_radio import seed_stored_radio

    database = tmp_path_factory.mktemp('stored-radio') / 'source.db'
    with stored_fresh_template.open(database) as source:
        yield capture_template(source, seed_stored_radio(source))


@pytest.fixture(scope='session')
def vibe_menu_template(_pristine_current_schema, tmp_path_factory):
    from tests.prepared_fixture_support import prepared_template
    from tests.store_fixture_support import reuse_reporting_reader
    from tests.test_growth_readiness import publish_vibe_menus

    # Register once here: importing a session fixture into several test modules
    # creates separate pytest owners and repeats the same profile preparation.
    def seed(source):
        with pytest.MonkeyPatch.context() as patch, reuse_reporting_reader(source, patch):
            return publish_vibe_menus(source)
    path = tmp_path_factory.mktemp('vibe-menu-inputs') / 'source.db'
    with prepared_template(_pristine_current_schema, seed, database=path) as template:
        yield template


@pytest.fixture
def vibe_menus(store, vibe_menu_template):
    return vibe_menu_template.restore(store)


@pytest.fixture(scope='session')
def recent_growth_vibes(tmp_path_factory):
    from tests.prepared_fixture_support import prepared_template
    from tests.store_fixture_support import reuse_reporting_reader, use_native_sql_calls
    from tests.test_growth_readiness import publish_vibe_menus

    def seed(source):
        source.accounts.upsert_account('main', None, True)
        with pytest.MonkeyPatch.context() as patch, reuse_reporting_reader(source, patch):
            use_native_sql_calls(patch)
            publish_vibe_menus(source, genre_reserves=False, retain_payload=False)

    database = tmp_path_factory.mktemp('recent-growth-vibes') / 'source.db'
    with consumer_schema() as schema, prepared_template(schema, seed, database=database) as template:
        yield template


@pytest.fixture
def recent_growth_store(tmp_path, recent_growth_vibes):
    with recent_growth_vibes.open(tmp_path / 'growth.db') as store:
        yield store


@pytest.fixture(scope="session")
def radio_browser_template(_pristine_current_schema):
    from tests.onboarding_support import publish_personal_mix
    from tests.prepared_fixture_support import prepared_template

    with prepared_template(_pristine_current_schema,
                           lambda source: publish_personal_mix(source, now=1)) as template:
        yield template


@pytest.fixture(scope="session")
def radio_catalog_template(_pristine_current_schema):
    from tests.prepared_fixture_support import prepared_template
    from tests.radio_session_support import seed_pool

    with prepared_template(_pristine_current_schema, seed_pool) as template:
        yield template


@pytest.fixture(scope="session")
def radio_genre_template(_pristine_current_schema):
    from tests.prepared_fixture_support import prepared_template
    from tests.test_radio_genres import seed_genre_pools

    # Keep all nine current likeness groups, 108 recordings, metadata and typed publications.
    # Each consumer receives private SQL, retained files and detached rows.
    with prepared_template(_pristine_current_schema, seed_genre_pools) as template:
        yield template


@pytest.fixture(scope="session")
def measured_sounds_catalog_template(_pristine_current_schema):
    from tests.prepared_fixture_support import prepared_template
    from tests.store_fixture_support import use_native_sql_calls
    from tests.test_home_vibe import seed_sounds_catalog

    def seed(source):
        with pytest.MonkeyPatch.context() as patch:
            use_native_sql_calls(patch)
            return seed_sounds_catalog(source)

    with prepared_template(_pristine_current_schema, seed) as template:
        yield template


@pytest.fixture(scope="session")
def measured_sounds_template(_pristine_current_schema, measured_sounds_catalog_template):
    from tests.prepared_fixture_support import prepared_template
    from tests.store_fixture_support import use_native_sql_calls
    from tests.test_home_vibe import publish_sounds

    # Keep the complete default measured input. The distinct by-mode comparison
    # still builds its own audio pattern in the test that exercises it.
    def seed(source):
        with pytest.MonkeyPatch.context() as patch:
            use_native_sql_calls(patch)
            publish_sounds(source, measured_sounds_catalog_template.restore(source))

    with prepared_template(_pristine_current_schema, seed) as template:
        yield template


@pytest.fixture(scope='session')
def measured_home_templates(_pristine_current_schema, measured_sounds_template):
    """Prepare each ordinary consumer prefix once, after the unchanged input boundary."""
    from tests.prepared_fixture_support import prepared_template

    with ExitStack() as resources:
        templates = {}

        def prepared(kind):
            assert kind in {'backend', 'browser'}
            if kind not in templates:
                def build(source):
                    measured_sounds_template.restore(source)
                    if kind == 'backend':
                        from tests.test_home_tuning import prepare_tuning_home
                        prepare_tuning_home(source, 1000)
                    else:
                        from tests.measured_home_support import prepare
                        identity = source.accounts.upsert_account('main', None, True)
                        # Match live_app's pre-preparation state, including its
                        # existing playlist. live_app later upserts these same
                        # identities while creating the private application.
                        source.playlists.upsert_playlist(identity, 'PLZ', 'Old Mix', 3, 'h', 0.0)
                        prepare(source)

                templates[kind] = resources.enter_context(
                    prepared_template(_pristine_current_schema, build))
            return templates[kind]

        yield prepared


@pytest.fixture
def measured_browser_home_store(store, measured_home_templates):
    measured_home_templates('browser').restore(store)
    return store


@pytest.fixture(scope="session")
def home_seed_templates(_pristine_current_schema):
    from tests.home_prepared_support import seed
    from tests.prepared_fixture_support import prepared_template
    from tests.recommendation_support import publish_bundles
    from tests.store_fixture_support import use_native_sql_calls

    # Keep four- and eight-track consumers distinct, including the genuinely
    # unpublished cold-start input. No source has already prepared Home menus.
    with ExitStack() as resources:
        templates = {}

        def inputs(tracks_per_lane=8, *, publish=True):
            key = (tracks_per_lane, publish)
            if key not in templates:
                def build(source):
                    with pytest.MonkeyPatch.context() as patch:
                        use_native_sql_calls(patch)
                        if not publish or tracks_per_lane == 4:
                            return seed(source, tracks_per_lane=tracks_per_lane, publish=publish)
                        unprepared = inputs(tracks_per_lane, publish=False)
                        bundles = unprepared.restore(source)
                        publish_bundles(source, bundles, vibes=True)
                        return bundles

                templates[key] = resources.enter_context(
                    prepared_template(_pristine_current_schema, build))
            return templates[key]

        yield inputs


@pytest.fixture(scope="session")
def home_seed_template(home_seed_templates):
    return home_seed_templates(4)


@pytest.fixture(scope="session")
def home_prepared_template(_pristine_current_schema, home_seed_template):
    from tests.prepared_fixture_support import prepared_template
    from tests.home_fixture_support import service
    from yt_playlist.rec import home_cards, taste_analysis

    def build(source):
        home_seed_template.restore(source)
        taste_analysis.prepare_library_summary(source, 1000)
        result = service(source).cards(home_cards.CardsRequest(1000, record=False))
        assert result.protos
        return {'menus': [{'protos': result.protos}], 'built_at': 1000}

    with prepared_template(_pristine_current_schema, build) as template:
        yield template


@pytest.fixture(scope='session')
def mode_cards_inputs_template(_pristine_current_schema):
    from tests.prepared_fixture_support import prepared_template
    from tests.test_mode_cards_route import _seed_bundles

    # Both original modes and every twenty-track surface, before Home
    # preparation or exposure. Fresh-only consumers still publish their change.
    with prepared_template(_pristine_current_schema, _seed_bundles) as template:
        yield template


@pytest.fixture(scope='session')
def mode_cards_home_template(_pristine_current_schema, mode_cards_inputs_template):
    from tests.prepared_fixture_support import prepared_template
    from tests.test_mode_cards_route import prepare_home
    from yt_playlist.rec import taste_analysis

    def build(source):
        mode_cards_inputs_template.restore(source)
        # Match _client's account-before-preparation order, without creating
        # an app or recording any route's offer on the shared source.
        source.accounts.upsert_account('main', None, True)
        prepare_home(source)
        return taste_analysis.library_summary(source)

    with prepared_template(_pristine_current_schema, build) as template:
        yield template


@pytest.fixture(scope='session')
def genre_candidates_template(_pristine_current_schema, tmp_path_factory):
    from tests.prepared_fixture_support import prepared_template
    from tests.test_home_other_genres import seed_genres

    # Keep the original six genres, four lanes and twenty songs per lane.
    # Give memory input private evidence before function-scoped homes exist.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv('YT_PLAYLIST_HOME', str(tmp_path_factory.mktemp('genre-candidates-home')))
        with prepared_template(_pristine_current_schema,
                               seed_genres) as template:
            yield template


@pytest.fixture
def genre_candidates(store, genre_candidates_template):
    return genre_candidates_template.restore(store)


@pytest.fixture(scope='session')
def fresh_genre_candidates_template(_pristine_current_schema):
    from tests.prepared_fixture_support import prepared_template
    from tests.test_fresh_pool import _without_fresh

    with prepared_template(_pristine_current_schema, _without_fresh) as template:
        yield template


@pytest.fixture(scope='session')
def fresh_home_template(_pristine_current_schema, fresh_genre_candidates_template):
    from tests.home_fixture_support import returning_listener
    from tests.prepared_fixture_support import prepared_template
    from tests.test_mode_cards_route import prepare_home
    from yt_playlist.rec import taste_analysis

    def build(source):
        fresh_genre_candidates_template.restore(source)
        returning_listener(source, 'mixes', now=1000)
        source.accounts.upsert_account('main', None, True)
        prepare_home(source)
        return taste_analysis.library_summary(source)

    with prepared_template(_pristine_current_schema, build) as template:
        yield template


@pytest.fixture(scope='session')
def adaptive_library_template(_pristine_current_schema):
    from tests.prepared_fixture_support import prepared_template
    from tests.group_support import library

    # Real group discovery, bundles and serving, with no prepared Home menus.
    # In particular, the history-retirement regression must accumulate its own.
    with prepared_template(_pristine_current_schema, library) as template:
        yield template



@pytest.fixture(scope="session")
def _pristine_installed_schema(_pristine_current_schema):
    """Only the supported numbered layout belongs in consumer matrices."""
    def template(version):
        assert version == 107, 'Pre-release schemas are reset rather than converted'
        return _pristine_current_schema
    return template


@pytest.fixture(scope='session')
def _admitted_installed_schema(tmp_path_factory, _pristine_installed_schema):
    """Admission is setup for publication consumers, owned separately in startup tests."""
    from tests.prepared_fixture_support import assert_upgrade_phase, prepared_template

    root = tmp_path_factory.mktemp('admitted-installed-schemas')
    templates = {}
    with ExitStack() as resources:
        def template(version):
            if version not in templates:
                admitted = resources.enter_context(prepared_template(
                    _pristine_installed_schema(version), lambda source: None,
                    database=root / f'{version}.db', run_migrations=True))
                assert_upgrade_phase(admitted, version)
                # PreparedTemplate owns the admitted source's revision tracker
                # and installs its TEMP guards when restoring each consumer.
                templates[version] = admitted
            return templates[version]

        yield template


@pytest.fixture(scope='session')
def _bounded_installed_schema(tmp_path_factory):
    """Build empty publication inputs below admission, with real TEMP guards."""
    from tests.prepared_fixture_support import assert_upgrade_phase, prepared_template
    from tests.store_fixture_support import bounded_consumer_schema
    from yt_playlist.core.migrations.runner import RELEASE_VERSION

    root = tmp_path_factory.mktemp('bounded-installed-schemas')
    templates = {}
    with ExitStack() as resources:
        def template(version):
            assert version == RELEASE_VERSION, 'Pre-release schemas are reset rather than converted'
            if version not in templates:
                with bounded_consumer_schema((('rock', 'Rock'), ('jazz', 'Jazz'))) as schema:
                    templates[version] = resources.enter_context(prepared_template(
                        schema, lambda source: None, database=root / f'{version}.db'))
                assert_upgrade_phase(templates[version], version)
            return templates[version]

        yield template


@pytest.fixture
def consumer_store(_pristine_current_schema, request):
    """Create owned empty consumers; populated reopens still use real admission."""
    def create(path=":memory:", *, snapshot_guards=True):
        started = time.perf_counter()
        target = Store(path)
        request.addfinalizer(target.conn.close)
        try:
            # Disposable consumers require real commits and restart visibility,
            # without host power-loss durability for their private input files.
            target.conn.execute('PRAGMA synchronous=OFF')
            assert not target.conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' LIMIT 1").fetchone(), \
                'Consumer templates are only for a new empty Store; populated reopens need init_schema()'
            initialize_consumer(target, _pristine_current_schema, snapshot_guards=snapshot_guards)
        finally:
            request.node.user_properties.append(('consumer_initialization_seconds', time.perf_counter() - started))
        return target
    return create


@pytest.fixture
def file_backed_store(tmp_path, _pristine_current_schema):
    s = Store(tmp_path / "store.db")
    try:
        s.conn.execute('PRAGMA synchronous=OFF')
        initialize_consumer(s, _pristine_current_schema)
        yield s
    finally:
        s.conn.close()


@pytest.fixture
def unlocked_home_controls(monkeypatch):
    """Isolate existing post-unlock feature tests from onboarding preparation.

    Growth readiness and journey tests deliberately do not use this fixture.
    """
    from yt_playlist.rec import account_growth
    from yt_playlist.composition import vibes_access_composition
    monkeypatch.setattr(account_growth, 'retained_access', lambda *_args: True)
    monkeypatch.setattr(vibes_access_composition, 'allowed', lambda *_args, **_kwargs: True)

    monkeypatch.setattr(account_growth, 'view', lambda *_args, **_kwargs: {
        'nodes': [], 'trails': [], 'achievements': [], 'health': {'total': 0, 'processed': 0},
        'vibes_ready': True, 'ready_areas': {'directions': True, 'discover': True, 'recent': True},
        'ready_formats': {'mixes': True, 'albums': False, 'radio': False},
        'main_unlocks_complete_at': 1,
        'home_choice_available': False})


@pytest.fixture
def canonical_genre_matcher(monkeypatch):
    """Provider matching tests use the catalog rather than a prior app's settings."""
    from yt_playlist.providers import genres

    monkeypatch.setattr(genres, '_active', None)
    monkeypatch.setattr(genres, '_active_keys', None)
    matcher = genres.GenreMatcher.from_values(genres.build_canon(genres.builtin_names()))
    monkeypatch.setattr(genres, 'snapshot', lambda store: matcher)


def only_provider(store, name):
    """Configure the enrichment waterfall to run exactly one provider (others disabled), lets a
    route-level test exercise the single-icon waterfall while isolating one provider's behavior."""
    from yt_playlist.providers import enrichment as E
    E.save_config(store, [{"name": p["name"], "enabled": p["name"] == name} for p in E.PROVIDERS])


def seed_catalog_track(store, key, title, artist, *, video_id=None, track_id=None, **metadata):
    """Seed explicit catalog subjects for tests whose opaque keys/IDs are part of the fixture."""
    from yt_playlist.core.db_writes import atomic_write
    from yt_playlist.repos.track_sources import save_to_library

    # A live app can share this connection with startup/maintenance work. Keep
    # the recording and source in one admitted write, as the real writer does.
    with atomic_write(store):
        rid = store.conn.execute(
            'INSERT INTO recordings(id,identity_key,title,artist) VALUES (?,?,?,?)',
            (track_id,key,title,artist)).lastrowid
        ref = None if video_id else 'fixture:'+key
        source_columns = 'id,recording_id,video_id,source_ref,title,artist,orig_title,orig_artist'
        source_values = (rid,rid,video_id,ref,title,artist,title,artist)
        if 'source_type' in {row[1] for row in store.conn.execute('PRAGMA table_info(track_sources)')}:
            source_columns += ',source_type'
            source_values += ('youtube' if video_id is not None else 'unresolved',)
        store.conn.execute(f'INSERT INTO track_sources({source_columns}) '
                           f'VALUES ({",".join("?" for _ in source_values)})', source_values)
        from yt_playlist.repos import source_metadata
        source_metadata.refresh_entries(store.conn, (rid,))
        save_to_library(store.conn, (rid,), None, origin='fixture')
        store.conn.execute("INSERT INTO recording_aliases VALUES (?,?,'fixture')", (key,rid))
        if metadata:
            from yt_playlist.repos import metadata_writes as metadata_owner
            # The metadata owner validates each field. Resolving the complete
            # catalog view's columns again for every seeded track is redundant.
            for field,value in metadata.items():
                metadata_owner.select(store.conn,rid,field,value,'fixture')
        from yt_playlist.repos import artist_catalog as artists
        artists.observe(store.conn,rid,artist,browse_id=metadata.get('artist_browse_id'))
    return rid


class FakeClient:
    def __init__(self, playlists=None, tracks=None, history=None, search_results=None, catalog=None,
                 albums=None, song_durations=None, owned_releases=None, artists=None):
        self._playlists = playlists or []          # [{"playlistId","title","count"}]
        self._playlist_metadata = {row['playlistId']: dict(row) for row in self._playlists}
        self._tracks = tracks or {}                # {playlistId: [track dict, ...]}
        self._history = history or []              # [track dict, ...]
        self._search_results = search_results or []  # list returned by search()
        self._catalog = dict(catalog or {})        # {video_id: track_dict}
        self._song_durations = dict(song_durations or {})  # {video_id: seconds} for get_song
        self._albums = albums or {}                # {browseId: album dict (get_album shape)}
        self._owned_releases = owned_releases or {}  # {browseId: privately owned release dict}
        self._artists = artists or {}              # {browseId: artist dict (get_artist shape)}
        for tlist in self._tracks.values():        # auto-seed: a client knows its own tracks
            for t in tlist:
                if t.get("videoId"):
                    self._catalog.setdefault(t["videoId"], t)
        self.created = []; self.added = []; self.removed = []; self.deleted = []; self.edited = []
        self.rated = []                            # [(videoId, rating), ...] from rate_song
    def get_library_playlists(self, limit=25):
        playlists = [dict(row) for key, row in self._playlist_metadata.items() if key not in self.deleted]
        return playlists[:limit] if limit is not None else playlists
    def get_playlist(self, playlistId, limit=100):
        if playlistId in self.deleted:
            from ytmusicapi.exceptions import YTMusicServerError
            raise YTMusicServerError("Server returned HTTP 404: Not Found.")
        tracks = list(self._tracks.get(playlistId, []))
        metadata = self._playlist_metadata.get(playlistId, {})
        return {"tracks": tracks[:limit] if limit is not None else tracks,
                "trackCount": len(tracks), "title": metadata.get('title'),
                "description": metadata.get('description')}
    def get_history(self): return list(self._history)
    def get_library_albums(self, limit=25): return []
    def get_library_songs(self, limit=25): return []
    def get_album(self, browseId): return self._albums.get(browseId, {})
    def get_library_upload_album(self, browseId): return self._owned_releases.get(browseId, {})
    def get_artist(self, browseId): return self._artists.get(browseId, {})
    def create_playlist(self, title, description, *, video_ids=None):
        pid = f"PL_NEW_{len(self.created)}"; self.created.append((pid, title, description))
        self._playlist_metadata[pid] = {'playlistId': pid, 'title': title, 'description': description}
        self._tracks[pid] = [self._catalog[vid] for vid in video_ids or () if vid in self._catalog]
        return pid
    def add_playlist_items(self, playlistId, videoIds, *, duplicates=False):
        self.added.append((playlistId, list(videoIds)))
        dst = self._tracks.setdefault(playlistId, [])
        results = []
        for vid in videoIds:
            t = self._catalog.get(vid)
            if t is not None:
                dst.append(t)
                if t.get("setVideoId"):
                    results.append({"videoId": vid, "setVideoId": t["setVideoId"]})
        return {"status": "STATUS_SUCCEEDED", "playlistEditResults": results}
    def ensure_playlist_items(self, playlistId, items, *, exact=False):
        if exact and items:
            tracks = list(self._tracks.get(playlistId, []))
            used = set()
            matched = []
            for item in items:
                idx = next((i for i, track in enumerate(tracks)
                            if i not in used and track['videoId'] in item['videoIds']), -1)
                if idx >= 0:
                    used.add(idx)
                matched.append(idx)
            extras = [track for i, track in enumerate(tracks) if i not in used]
            if extras:
                self.remove_playlist_items(playlistId, extras)
            present = {track['videoId'] for track in self._tracks.get(playlistId, [])}
            missing = []
            for item, idx in zip(items, matched):
                if idx < 0 and not present.intersection(item['videoIds']):
                    missing.append(item['videoId'])
                    present.add(item['videoId'])
            for start in range(0, len(missing), 100):
                self.add_playlist_items(playlistId, missing[start:start + 100])
            return
        present = {track['videoId'] for track in self._tracks.get(playlistId, [])}
        missing = [item['videoId'] for item in items if not present.intersection(item['videoIds'])]
        for start in range(0, len(missing), 100):
            self.add_playlist_items(playlistId, missing[start:start + 100])
    def remove_playlist_items(self, playlistId, videos):
        self.removed.append((playlistId, list(videos)))
        handles = {v["setVideoId"] for v in videos if v.get("setVideoId")}
        gone = {v.get("videoId") for v in videos if not v.get("setVideoId")}
        self._tracks[playlistId] = [t for t in self._tracks.get(playlistId, [])
                                   if t.get("setVideoId") not in handles and t.get("videoId") not in gone]
    def delete_playlist(self, playlistId): self.deleted.append(playlistId)
    def rate_song(self, videoId, rating): self.rated.append((videoId, rating))
    def search(self, query, filter="songs", *, ignore_spelling=False): return list(self._search_results)
    def get_song(self, videoId):
        secs = self._song_durations.get(videoId)
        catalog = self._catalog.get(videoId) or {}
        if secs is None:
            secs = catalog.get("duration_seconds")
        details = {"videoId": videoId}
        if catalog.get('title'):
            details['title'] = catalog['title']
        artists = catalog.get('artists') or []
        if artists:
            details['author'] = ', '.join(artist['name'] for artist in artists if artist.get('name'))
        if secs is not None:
            details["lengthSeconds"] = str(secs)   # real ytmusicapi returns it as a string
        return {"videoDetails": details, "playabilityStatus": {"status": "OK"}}
    def edit_playlist(self, playlistId, **kw):
        self.edited.append((playlistId, kw))
        for field in ('title', 'description'):
            if field in kw:
                self._playlist_metadata.setdefault(playlistId, {'playlistId': playlistId})[field] = kw[field]
        move = kw.get("moveItem")
        if move:
            moved, successor = move if isinstance(move, tuple) else (move, None)
            tracks = self._tracks.get(playlistId, [])
            item = next(t for t in tracks if t.get("setVideoId") == moved)
            tracks.remove(item)
            index = next((i for i, t in enumerate(tracks) if t.get("setVideoId") == successor), len(tracks))
            tracks.insert(index, item)
        return "STATUS_SUCCEEDED"

def _track(vid, title, artist, dur=200, album="Alb", set_video_id=None):
    t = {"videoId": vid, "title": title, "artists": [{"name": artist}],
         "album": {"name": album}, "duration_seconds": dur}
    if set_video_id is not None:
        t["setVideoId"] = set_video_id
    return t
