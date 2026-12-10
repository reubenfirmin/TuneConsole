"""Shared browser fixtures registered once for mixed paths and node selectors.

Pytest can collect more than one Directory node for tests/browser in a mixed
selection. Plugin fixtures remain visible to every such node.
"""
import pathlib
import logging
import os
import socket
import sys
import tempfile
from contextlib import contextmanager

import pytest

from tests.live_server import LiveServer
from tests.home_fixture_support import (  # noqa: F401 - shared fixtures
    home_page_bytecode, home_pages_only, without_metadata_providers,
)

_BROWSER_DIR = pathlib.Path(__file__).parent / 'browser'
_REAL_GENRE_PROVIDER_MODULES = frozenset({'test_genres_browser.py', 'test_road_trip_browser.py'})


@pytest.fixture(scope='session', autouse=True)
def _gate_diagnostic_screenshots():
    """Skip unasserted path-based review screenshots unless TUNECONSOLE_VISUAL_REVIEW=1.

    Pixel-assertion calls that omit `path` (returning PNG bytes) and Playwright's
    own `--screenshot=only-on-failure` hook always execute normally.
    """
    if os.getenv('TUNECONSOLE_VISUAL_REVIEW') == '1':
        yield
        return
    try:
        from playwright.sync_api import Locator, Page
    except ImportError:
        yield
        return
    orig_page, orig_locator = Page.screenshot, Locator.screenshot

    def _gated(original):
        def wrapper(self, *args, **kwargs):
            if kwargs.get('path') is not None and 'pytest_playwright' not in sys._getframe(1).f_code.co_filename:
                return b''
            return original(self, *args, **kwargs)
        return wrapper

    Page.screenshot = _gated(orig_page)
    Locator.screenshot = _gated(orig_locator)
    try:
        yield
    finally:
        Page.screenshot = orig_page
        Locator.screenshot = orig_locator


@pytest.fixture(scope='session', autouse=True)
def _skip_passing_only_on_failure_artifacts():
    """Avoid capturing and discarding screenshots/traces on passing tests.

    pytest-playwright screenshots every page and calls ``context.tracing.stop``
    when closing a context even with ``--screenshot=only-on-failure`` and no
    tracing enabled, then deletes the PNG after a passing test. Checking the
    test report preserves failure screenshots identically while skipping that
    unneeded Chromium IPC on every passing browser case.
    """
    try:
        from playwright.sync_api import Clock
        from pytest_playwright.pytest_playwright import ArtifactsRecorder
    except ImportError:
        yield
        return
    import weakref

    original_create = ArtifactsRecorder.on_did_create_browser_context
    original_close = ArtifactsRecorder.on_will_close_browser_context
    original_clock_install = Clock.install
    installed_clocks = weakref.WeakSet()

    def _clock_install(self, *args, **kwargs):
        result = original_clock_install(self, *args, **kwargs)
        installed_clocks.add(self)
        return result

    def _on_did_create_browser_context(self, context):
        original_create(self, context)
        # Skip only <main>'s 0.5s entrance translateY animation during browser
        # tests so Playwright click/hover stability checks do not stall ~0.5-1s
        # after every page navigation or reload. Uses adoptedStyleSheets so DOM
        # elements and document.styleSheets remain untouched.
        context.add_init_script("""(() => {
            if (typeof CSSStyleSheet === 'undefined' || !('adoptedStyleSheets' in document)) return;
            const sheet = new CSSStyleSheet();
            sheet.replaceSync('main { animation-name: none !important; }');
            document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
        })();""")

    def _on_will_close_browser_context(self, context):
        # Detach active page/context route handlers first so in-flight
        # route.fetch() callbacks cannot reject with TargetClosedError during
        # teardown (or fire again when frozen fake clocks are resumed below).
        pages = list(context.pages)
        for open_page in pages:
            try:
                open_page.unroute_all(behavior='ignoreErrors')
            except Exception:
                pass
        try:
            context.unroute_all(behavior='ignoreErrors')
        except Exception:
            pass
        # Always resume any paused fake clocks before context teardown so
        # Playwright never closes a page stuck with a frozen fake clock.
        for open_page in pages:
            clock = getattr(open_page, 'clock', None)
            if clock is not None and clock in installed_clocks:
                installed_clocks.discard(clock)
                try:
                    clock.resume()
                except Exception:
                    pass
        node = getattr(self._request, 'node', None)
        rep_call = getattr(node, 'rep_call', None)
        rep_setup = getattr(node, 'rep_setup', None)
        passed = (rep_call is not None and not rep_call.failed
                  and (rep_setup is None or not rep_setup.failed))
        screenshot_option = self._pytestconfig.getoption('--screenshot')
        if not self._capture_trace and (
                screenshot_option == 'off'
                or (screenshot_option == 'only-on-failure' and passed)):
            return
        return original_close(self, context)

    Clock.install = _clock_install
    ArtifactsRecorder.on_did_create_browser_context = _on_did_create_browser_context
    ArtifactsRecorder.on_will_close_browser_context = _on_will_close_browser_context
    try:
        yield
    finally:
        Clock.install = original_clock_install
        ArtifactsRecorder.on_did_create_browser_context = original_create
        ArtifactsRecorder.on_will_close_browser_context = original_close


@pytest.fixture(scope='session')
def _browser_static_cache():
    """Session-scoped immutable static asset and bundle cache for browser tests."""
    from email.utils import formatdate
    import hashlib
    import mimetypes
    import stat as stat_mod

    from starlette.datastructures import Headers
    from starlette.responses import Response
    from starlette.staticfiles import NotModifiedResponse
    from yt_playlist.web import app as webapp
    from yt_playlist.web.fao_static import ManagedStaticFiles, STATIC_BUNDLES, _cache_control

    static_dir = (pathlib.Path(webapp.__file__).parent / 'static').resolve()
    shared_bundles = {}
    shared_files = {}
    shared_fao_reads = {}

    class _CachedBrowserStaticFiles(ManagedStaticFiles):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._is_package_static = (
                self.directory is not None and pathlib.Path(self.directory).resolve() == static_dir
            )

        def bundle(self, path):
            if not self._is_package_static:
                return super().bundle(path)
            cached = shared_bundles.get(path)
            if cached is None:
                cached = shared_bundles[path] = super().bundle(path)
            return cached

        async def get_response(self, path, scope):
            if not self._is_package_static or scope['method'] not in ('GET', 'HEAD'):
                return await super().get_response(path, scope)
            if path in STATIC_BUNDLES:
                return self.bundle_response(path, scope)
            request_headers = Headers(scope=scope)
            if request_headers.get('range') is not None:
                return await super().get_response(path, scope)
            entry = shared_files.get(path)
            if entry is None:
                full_path, stat_result = self.lookup_path(path)
                if stat_result is None or not stat_mod.S_ISREG(stat_result.st_mode):
                    return await super().get_response(path, scope)
                content = pathlib.Path(full_path).read_bytes()
                media_type = mimetypes.guess_type(full_path)[0] or 'application/octet-stream'
                if pathlib.Path(full_path).name == 'app-styles.css':
                    etag = f'"{hashlib.sha256(content).hexdigest()}"'
                    last_modified = None
                else:
                    etag = '"' + hashlib.md5(
                        f'{stat_result.st_mtime_ns}:{stat_result.st_size}'.encode(),
                        usedforsecurity=False,
                    ).hexdigest() + '"'
                    last_modified = formatdate(stat_result.st_mtime_ns // 10**9, usegmt=True)
                entry = shared_files[path] = (content, media_type, etag, last_modified)
            content, media_type, etag, last_modified = entry
            headers = {
                'etag': etag,
                'content-length': str(len(content)),
            }
            if last_modified is not None:
                headers['last-modified'] = last_modified
            if path == 'app-styles.css' or b'v=' in (scope.get('query_string') or b''):
                headers['cache-control'] = _cache_control(scope)
            if self.is_not_modified(headers, request_headers):
                return NotModifiedResponse(headers)
            return Response(
                content if scope['method'] == 'GET' else b'',
                media_type=media_type,
                headers=headers,
            )

    return static_dir, _CachedBrowserStaticFiles, shared_fao_reads


@pytest.fixture(autouse=True)
def _browser_app_fast_paths(request, monkeypatch, browser_template_bytecode, _browser_static_cache):
    """Share source-checked Jinja bytecode, immutable static assets, and skip cold genre-matcher rebuilds."""
    if _BROWSER_DIR not in request.node.path.parents:
        return
    from yt_playlist.core import fao
    from yt_playlist.web import app as webapp

    static_dir, cached_static_cls, shared_fao_reads = _browser_static_cache
    templates = webapp.Jinja2Templates

    def compiled_templates(*args, **kwargs):
        result = templates(*args, **kwargs)
        result.env.bytecode_cache = browser_template_bytecode
        return result

    orig_fao_read = fao.read

    def cached_static_fao_read(path, *args, **kwargs):
        if not args and not kwargs:
            p = pathlib.Path(path)
            if p.parent == static_dir:
                key = str(p)
                cached = shared_fao_reads.get(key)
                if cached is None:
                    cached = shared_fao_reads[key] = orig_fao_read(path)
                return cached
        return orig_fao_read(path, *args, **kwargs)

    monkeypatch.setattr(webapp, 'Jinja2Templates', compiled_templates)
    monkeypatch.setattr(webapp, 'ManagedStaticFiles', cached_static_cls)
    monkeypatch.setattr(webapp, 'preload_home_templates', lambda _env: None)
    monkeypatch.setattr(fao, 'read', cached_static_fao_read)
    if request.node.path.name not in _REAL_GENRE_PROVIDER_MODULES:
        request.getfixturevalue('without_metadata_providers')


@pytest.fixture(scope='session')
def browser_type_launch_args(browser_type_launch_args, stdlib_test_storage):
    """Keep Chromium's singleton socket below the Unix socket path limit.

    The selected fixture volume can have an arbitrarily long path. Chromium
    creates its persistent-profile socket under TMPDIR, even when its profile
    lives elsewhere. Give the browser a short alias to the same owned storage;
    Python temporaries and all browser data still use the selected volume.
    """
    # Chromium in the CI container hangs while evaluating injected scripts when
    # TMPDIR uses /proc/<parent>/fd/<descriptor>. A filesystem symlink keeps the
    # short socket path without that cross-process procfs dependency. Only this
    # tiny alias lives on /tmp; browser data stays on the selected fixture volume.
    with tempfile.TemporaryDirectory(dir='/tmp', prefix='tc-browser-') as alias:
        temporary = pathlib.Path(alias) / 'tmp'
        temporary.symlink_to(stdlib_test_storage, target_is_directory=True)
        yield {**browser_type_launch_args, 'env': {
            **os.environ, **browser_type_launch_args.get('env', {}), 'TMPDIR': str(temporary)}}


@contextmanager
def stalled_page_routes(page):
    """Own deliberately unanswered routes until their cancellation checks finish."""
    from playwright.sync_api import Error

    held = []
    try:
        yield held
    finally:
        while held:
            route = held.pop(0)
            try:
                route.abort()
            except Error as error:
                if str(error) != 'Route.abort: Route is already handled!':
                    raise
                # Playwright 1.60 can cancel the driver request while leaving
                # Python's handler future unresolved. The driver has already
                # handled this request; fallback releases that local future.
                route.fallback()
        page.unroute_all(behavior='ignoreErrors')


@pytest.fixture
def stalled_routes(page):
    with stalled_page_routes(page) as held:
        yield held


@pytest.fixture(autouse=True)
def restore_server_logging(request):
    """A live test server's dictConfig must not replace later tests' logging policy."""
    if _BROWSER_DIR not in request.node.path.parents:
        yield
        return
    saved = []
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi"):
        logger = logging.getLogger(name)
        saved.append((logger, list(logger.handlers), logger.level, logger.propagate, logger.disabled))
    yield
    for logger, handlers, level, propagate, disabled in saved:
        for handler in logger.handlers:
            if handler not in handlers:
                handler.close()
        logger.handlers = handlers
        logger.setLevel(level)
        logger.propagate = propagate
        logger.disabled = disabled


def pytest_collection_modifyitems(items):
    """Everything under tests/browser/ is a live-browser test: auto-mark it `browser` so the default
    `-m 'not browser'` (pyproject addopts) deselects it. Browser tests need Playwright's `page` fixture,
    which isn't installed in the default test env. Run them explicitly with `-m browser`.

    The plugin receives the whole session's items, so marking is scoped to this
    directory; ordinary tests in mixed selections keep their existing markers."""
    for item in items:
        if _BROWSER_DIR in item.path.parents:
            item.add_marker("browser")


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def live_app(store, monkeypatch, browser_template_bytecode, without_metadata_providers):
    import uvicorn
    from yt_playlist.web.app import create_app
    from tests.conftest import FakeClient
    from yt_playlist.web import app as webapp

    # This FakeClient app consumes prepared state with automatic workers off.
    # Metadata tag matching has separate provider/startup owners; rebuilding its
    # full global matcher per app is unrelated to these rendered interactions.
    # The genre-editor browser module owns its own app and real configuration.
    templates = webapp.Jinja2Templates

    def compiled_templates(*args, **kwargs):
        result = templates(*args, **kwargs)
        result.env.bytecode_cache = browser_template_bytecode
        return result

    # Share source-checked compiled code, never an app's environment or rendered
    # responses. The first real request still pays for each cold compilation.
    monkeypatch.setattr(webapp, 'Jinja2Templates', compiled_templates)

    iid = store.accounts.upsert_account("main", None, True)
    store.playlists.upsert_playlist(iid, "PLZ", "Old Mix", 3, "h", 0.0)
    app = create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1.0)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    with LiveServer(server):
        yield f"http://127.0.0.1:{port}"


@pytest.fixture(scope='session')
def browser_template_bytecode():
    from tests.conftest import _get_session_jinja_bytecode_cache

    return _get_session_jinja_bytecode_cache()
