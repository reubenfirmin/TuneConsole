import hashlib
import logging
import os
import re
import signal
import threading
import time
from functools import partial
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

from markupsafe import Markup, escape
from jinja2 import DictLoader
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.datastructures import Headers
from starlette.middleware.gzip import GZipMiddleware, GZipResponder
from starlette.requests import ClientDisconnect
from yt_playlist.web.fao_static import APP_SHELL_SCRIPTS, HOME_SHELL_SCRIPTS, STATIC_BUNDLES, ManagedStaticFiles
from yt_playlist.web.app_lifecycle import application_lifespan
from yt_playlist.core import fao
from fastapi.templating import Jinja2Templates

from yt_playlist.web.icons import arrow_icon

from yt_playlist.core.bridge import Bridge
from yt_playlist.composition import updatecheck
from yt_playlist.core.activity import WorkClosing, WorkBudgetExceeded
from yt_playlist.core.storage_maintenance import RETIREMENT_MESSAGE, StorageMaintenance
from yt_playlist.library.local_music import LocalMusic
from yt_playlist.composition.update_composition import acquire_shutdown
from yt_playlist.rec.journeys import JOURNEY_LABELS
from yt_playlist.rec.taste_display import group_label
from yt_playlist.web.radio_session import PlaylistRadio
from yt_playlist.web.context import Ctx, is_htmx
from yt_playlist.web.jobs import SyncJobs
from yt_playlist.util.navigation import LINK_CONFIG, album_url, artist_url, playlist_url, track_url
from yt_playlist.util.genre_catalog import family_label
from yt_playlist.web.database_reads import DatabaseReadMiddleware
from yt_playlist.web.routes import build_all
from yt_playlist.web.routes.bridge import EXTENSION_ORIGINS, build as build_bridge_route
from yt_playlist.web.routes.home import preload_templates as preload_home_templates
from yt_playlist.web.routes import local_music as local_music_routes
from yt_playlist.web.routes import playlist_playback as playlist_playback_routes
from yt_playlist.rec import account_growth, home_vibe


home_vibe.configure_access(lambda store, now: account_growth.vibes_allowed(store, now))


def provider_search_url(provider, title, artist, mb_recording_id=None):
    """Link older findings by artist/title; AcousticBrainz only supports recording IDs."""
    query = " ".join(part for part in (artist, title) if part)
    if provider == "musicbrainz":
        return "https://musicbrainz.org/search?" + urlencode(
            {"query": query, "type": "recording", "method": "indexed"})
    if provider == "lastfm":
        return "https://www.last.fm/search/tracks?" + urlencode({"q": query})
    if provider == "discogs":
        return "https://www.discogs.com/search/?" + urlencode({"q": query, "type": "release"})
    if provider == "deezer":
        return "https://www.deezer.com/search/" + quote(query, safe="") + "/track"
    if provider == "acousticbrainz":
        return "https://acousticbrainz.org/" + quote(mb_recording_id or "", safe="")
    return None


_UI_STARTUP_GRACE_S = 120.0
_UI_CLOSE_GRACE_S = 30.0
_UI_HEARTBEAT_TIMEOUT_S = 300.0
BACKGROUND_WORK = True


class _UIPresence:
    """Track document leases: pagehide also fires during navigation and browser handoffs."""

    def __init__(self):
        self._startup_until = time.monotonic() + _UI_STARTUP_GRACE_S
        self._pages = {}
        self._lock = threading.Lock()

    def heartbeat(self, page):
        with self._lock:
            self._pages[page] = time.monotonic() + _UI_HEARTBEAT_TIMEOUT_S

    def goodbye(self, page):
        with self._lock:
            # Tokenless legacy pages and launcher heartbeats remain supported, but their
            # anonymous goodbye cannot reliably identify which document went away.
            if page and page in self._pages:
                self._pages[page] = time.monotonic() + _UI_CLOSE_GRACE_S

    def idle(self):
        with self._lock:
            now = time.monotonic()
            self._pages = {page: until for page, until in self._pages.items() if until > now}
            return now >= self._startup_until and not self._pages


def _install_idle_shutdown(app, templates):
    """The packaged launchers (Flatpak / .app) set YT_PLAYLIST_EXIT_ON_IDLE=1. They run headless with
    no terminal to Ctrl-C and no window to quit, so the UI heartbeats the server and it shuts itself
    down once the tab is gone — otherwise it lingers on the port and blocks the next launch. Off by
    default (a `uv run` dev server keeps running until you Ctrl-C it)."""
    if os.environ.get("YT_PLAYLIST_EXIT_ON_IDLE") != "1":
        templates.env.globals["exit_on_idle"] = False
        return
    templates.env.globals["exit_on_idle"] = True
    presence = _UIPresence()
    app.state._ui_presence = presence

    @app.post("/heartbeat")
    def _heartbeat(page: str = ""):
        presence.heartbeat(page)
        ctx = getattr(app.state, "ctx", None)
        if ctx is not None and hasattr(ctx, "work"):
            ctx.work.resume_idle()
        return Response(status_code=204)

    @app.post("/goodbye")
    def _goodbye(page: str = ""):
        presence.goodbye(page)
        return Response(status_code=204)

    def _monitor(stop):
        while not stop.wait(1.0):
            ctx = getattr(app.state, "ctx", None)
            # Always allow startup to settle, even after an initial page immediately navigates
            # away. Each document has its own lease, so one closing tab cannot evict another.
            # Missing beacons expire slowly enough to tolerate background timer throttling.
            if presence.idle():
                if ctx is not None:
                    acquired, _ = acquire_shutdown(ctx, reason="idle")
                    if acquired is None:
                        continue
                    # A returning UI can cancel an idle drain while the last job is finishing.
                    # Release the shutdown guards if its new lease arrived during this check.
                    if not presence.idle() or ctx.work.accepting:
                        for held in acquired:
                            held.release()
                        continue
                break
        if stop.is_set():
            return
        logging.getLogger("yt_playlist").info("UI idle — shutting down server")
        os.kill(os.getpid(), signal.SIGTERM)

    return _monitor

# Methods that don't change state: exempt from the cross-origin guard below.
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

_URL_RE = re.compile(r"\(?\s*(https?://[^)\s]+)\s*\)?")


def _linkify(text):
    """Escape text and replace each URL with an accessible source link, so bios keep
    their wording but lose the raw URLs (e.g. the Wikipedia/CC-BY-SA attribution stays clickable)."""
    if not text:
        return ""
    s, out, last = str(text), [], 0
    for m in _URL_RE.finditer(s):
        out.append(escape(s[last:m.start()]))
        url = m.group(1)
        out.append(Markup('<a href="{}" target="_blank" rel="noopener nofollow" '
                          'aria-label="Open biography source" title="Open biography source">{}</a>')
                   .format(url, "Source"))
        last = m.end()
    out.append(escape(s[last:]))
    return Markup("").join(out)


_COMPRESSIBLE_CONTENT_TYPES = (
    'text/html',
    'application/json',
    'text/css',
    'text/javascript',
    'application/javascript',
    'image/svg+xml',
)


def _vary_header(response, value):
    existing = [part.strip() for part in (response.headers.get('vary') or '').split(',') if part.strip()]
    if value.lower() not in {item.lower() for item in existing}:
        response.headers['vary'] = ', '.join([*existing, value])


class _SafeGZipResponder(GZipResponder):
    """Compress only complete non-streaming HTML/JSON payloads without mutating cached headers."""

    async def send_with_compression(self, message) -> None:
        message_type = message['type']
        if message_type == 'http.response.debug':
            await self.send(message)
            return
        if message_type == 'http.response.start':
            # Copy the header list so cached/reused Response objects never keep
            # a mutated Content-Encoding header across independent replays.
            message = {**message, 'headers': list(message['headers'])}
            await super().send_with_compression(message)
            headers = Headers(raw=self.initial_message['headers'])
            content_type = headers.get('content-type', '').lower()
            if 'content-range' in headers or not any(
                content_type.startswith(prefix) for prefix in _COMPRESSIBLE_CONTENT_TYPES
            ):
                self.content_type_is_excluded = True
            return
        await super().send_with_compression(message)


class _SafeGZipMiddleware(GZipMiddleware):
    """Apply HTTP gzip compression safely alongside static, SSE, and range routes."""

    async def __call__(self, scope, receive, send) -> None:
        if scope['type'] != 'http' or scope.get('method') == 'HEAD':
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        if 'gzip' in headers.get('Accept-Encoding', '').lower():
            responder = _SafeGZipResponder(self.app, self.minimum_size, compresslevel=self.compresslevel)
            await responder(scope, receive, send)
            return
        await self.app(scope, receive, send)


def create_app(store, client_provider, *, now_fn=time.time,
               allowed_hosts=("localhost", "127.0.0.1", "::1"), setup=None,
               bridge=None, updater=None, background_work=None) -> FastAPI:
    # setup: optional Runtime-like collaborator (.configured, .credentials_present, .apply_setup).
    # When None, the app is treated as already configured and the /setup wizard is inert. This
    # keeps the existing two-arg call sites (and their tests) working unchanged.
    # bridge: optional shared Bridge for the extension WebSocket route. When None, one is created
    # here (kept optional so existing call sites work unchanged). The route authenticates the
    # extension by its origin, so there is no token to thread through.
    if bridge is None:
        bridge = Bridge()
    web_dir = Path(__file__).parent
    static_dir = web_dir / "static"
    templates = Jinja2Templates(directory=str(web_dir / "templates"))
    # Templates and their Python producers share a backend lifetime. Snapshot
    # source, including unused partials, so live edits cannot mix two versions.
    loader = templates.env.loader
    templates.env.loader = DictLoader({
        name: loader.get_source(templates.env, name)[0]
        for name in loader.list_templates()
    })
    templates.env.auto_reload = False
    template_digest = hashlib.md5()
    for name, source in sorted(templates.env.loader.mapping.items()):
        template_digest.update(name.encode())
        template_digest.update(source.encode())
    background_work = BACKGROUND_WORK if background_work is None else background_work
    stop = threading.Event()

    def preload_home():
        preload_home_templates(templates.env)
        str(asset_version)
        for path in STATIC_BUNDLES:
            static_files.bundle(path)

    def lifespan(app):
        return application_lifespan(app.state.ctx, stop, preload_home=preload_home,
                                    background_work=background_work, idle_monitor=idle_monitor)

    app = FastAPI(lifespan=lifespan)
    static_files = ManagedStaticFiles(directory=str(static_dir))
    app.mount("/static", static_files, name="static")
    allowed = set(allowed_hosts)
    # Cache-bust the front-end by a CONTENT hash across templates and top-level JS/CSS so browsers always
    # fetch the current build after an edit (otherwise stale client code can diverge). Content
    # (not mtime): Flatpak zeroes every packaged file's mtime for reproducible builds, so an mtime-based
    # version was constant ("0") across rebuilds and browsers kept running a stale app.js. Evaluated
    # Once per template response, memoized by file identity so a dev edit still
    # busts without a restart. Every asset URL in that response shares its token.
    shell_files = ({f'{name}.js' for name in HOME_SHELL_SCRIPTS if name != 'home'}
                   | {'audio-vibe-collection.js', 'audio-vibe-cards.js', 'storage-maintenance.js'})

    class _AssetVersion:
        _key = None
        _val = "0"
        _shell = "0"
        _frozen = False

        def _refresh(self):
            if self._frozen:
                return
            try:
                entries = []
                with os.scandir(static_dir) as scan:
                    for entry in scan:
                        name = entry.name
                        if name.endswith((".js", ".css")) or name == "favicon.svg":
                            stat = entry.stat()
                            entries.append((name, Path(entry.path),
                                            (name, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)))
                entries.sort(key=lambda item: item[0])
                key = tuple(item[2] for item in entries)
                if key != self._key:
                    h = hashlib.md5()
                    shell = hashlib.md5()
                    h.update(template_digest.digest())
                    for name, p, _ in entries:
                        data = fao.read_asset(p).bytes
                        h.update(data)
                        if name in shell_files:
                            shell.update(name.encode())
                            shell.update(data)
                    self._val, self._shell, self._key = h.hexdigest()[:12], shell.hexdigest()[:12], key
                if not updatecheck._is_editable_install():
                    self._frozen = True
            except (OSError, ValueError):
                self._val = self._shell = "0"

        def __str__(self):
            self._refresh()
            return self._val

        def context(self):
            self._refresh()
            return {"asset_v": self._val, "shell_v": self._shell}
    asset_version = _AssetVersion()
    templates.env.globals['app_shell_scripts'] = ' '.join(APP_SHELL_SCRIPTS)
    templates.env.globals['home_shell_scripts'] = ' '.join(HOME_SHELL_SCRIPTS)
    templates.env.globals["asset_v"] = asset_version
    templates.env.globals["shell_v"] = ""
    templates.context_processors.append(lambda request: asset_version.context())
    from yt_playlist.core.features import listening_charts_enabled
    templates.env.globals['listening_charts_enabled'] = listening_charts_enabled()
    templates.env.globals["arrow_icon"] = arrow_icon
    templates.env.globals["journey_labels"] = JOURNEY_LABELS
    templates.env.filters["linkify"] = _linkify
    templates.env.filters["family_label"] = family_label
    templates.env.filters["group_label"] = group_label
    templates.env.globals["provider_search_url"] = provider_search_url
    templates.env.globals["track_url"] = track_url
    from yt_playlist.util.music_catalog import SEARCH_SECTIONS
    templates.env.globals['music_search_sections'] = SEARCH_SECTIONS
    templates.env.globals.update(album_url=album_url, artist_url=artist_url, playlist_url=playlist_url,
                                 detail_link_config=LINK_CONFIG)
    from yt_playlist.web.artist_links import navigation
    templates.env.globals['artist_links'] = navigation(store.artists)
    from yt_playlist.web.mix_scaffolding import mix_scaffold_swatches
    templates.env.globals['mix_scaffold_swatches'] = mix_scaffold_swatches

    @app.middleware("http")
    async def guard_state_changes(request: Request, call_next):
        # This UI runs on loopback but is reachable by any web page the user visits
        # (and by DNS-rebinding attacks). Enforce two boundary checks:
        #   1. Host must be a known-local name on ALL HTTP requests -> blocks DNS
        #      rebinding against both sensitive GET endpoints and unsafe writes.
        #   2. On unsafe methods, Origin/Referer must match the exact target origin
        #      (scheme + loopback host + port), and browser cross-origin Sec-Fetch-Site
        #      headers are rejected even when Origin/Referer are omitted.
        raw_host = request.headers.get("host") or ""
        try:
            parsed_host = urlsplit("http://" + raw_host) if raw_host else None
            if parsed_host is not None:
                _ = parsed_host.port
            host_name = (parsed_host.hostname
                         if (parsed_host is not None and parsed_host.netloc == raw_host
                             and parsed_host.username is None and parsed_host.password is None)
                         else None)
        except ValueError:
            host_name = None
        if not host_name or host_name not in allowed:
            return PlainTextResponse("invalid host", status_code=400)
        if request.url.path.startswith('/api/music/') and host_name not in ('localhost', '127.0.0.1', '::1'):
            return PlainTextResponse('invalid host', status_code=400)
        if request.method not in _SAFE_METHODS:
            origin = request.headers.get("origin") or request.headers.get("referer")
            extension_collection = (origin in EXTENSION_ORIGINS and request.url.path in (
                '/audio-vibes/samples', '/audio-vibes/runs', '/audio-vibes/failures'))
            if origin and not extension_collection:
                try:
                    source = urlsplit(origin)
                    target = urlsplit(str(request.url))
                    _ = source.port
                except ValueError:
                    return PlainTextResponse("cross-origin request blocked", status_code=403)
                if (source.scheme not in ("http", "https") or source.hostname not in allowed
                        or (source.scheme, source.netloc) != (target.scheme, target.netloc)):
                    return PlainTextResponse("cross-origin request blocked", status_code=403)
            elif not extension_collection:
                fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
                if fetch_site and fetch_site not in ("same-origin", "none"):
                    return PlainTextResponse("cross-origin request blocked", status_code=403)
            ctx = getattr(app.state, "ctx", None)
            playback_request = request.url.path in (
                '/play', '/album/play', '/home/generate', '/home/generate/reconcile', '/now-playing/next', '/now-playing/rate', '/now-playing/toggle',
                '/radio/start', '/radio/stop', '/radio/select', '/radio/tune', '/radio/seen',
                '/home/tv/takeover', '/heartbeat', '/goodbye') or (
                request.url.path.startswith('/home/tv/playlist/') and request.url.path.endswith('/event')) or (
                request.url.path.startswith('/track/recording/') and request.url.path.endswith('/rating'))
            if ctx is not None and ctx.store.activity_paused and not playback_request:
                return PlainTextResponse(RETIREMENT_MESSAGE, status_code=503)
            if (ctx is not None and ctx.updater is not None
                    and ctx.updater.phase == "restarting"
                    and request.url.path not in ("/app-update/restart", "/app-update/restart/cancel", "/heartbeat", "/goodbye")):
                return PlainTextResponse("TuneConsole is restarting. Please wait.", status_code=503)
        ctx = getattr(app.state, "ctx", None)
        release = None
        if (ctx is not None and request.method not in _SAFE_METHODS
                and request.url.path not in ("/app-update/restart", "/app-update/restart/cancel", "/heartbeat", "/goodbye")):
            try:
                release = ctx.work.admit("request " + request.url.path)
            except WorkClosing:
                return PlainTextResponse('TuneConsole is closing.', status_code=503)
        try:
            with home_vibe.access_policy(account_growth.vibes_allowed):
                if release is not None:
                    with ctx.work.entered(release):
                        result = await call_next(request)
                else:
                    result = await call_next(request)
            if result.headers.get('content-type', '').lower().startswith('text/html'):
                _vary_header(result, 'X-App-Nav')
            return result
        finally:
            if release is not None:
                release()

    @app.exception_handler(ClientDisconnect)
    async def client_disconnected(request, error):
        return Response(status_code=499)

    @app.exception_handler(WorkClosing)
    async def closing_work(request, error):
        return PlainTextResponse('TuneConsole is closing.', status_code=503)

    @app.exception_handler(WorkBudgetExceeded)
    async def busy_publication(request, error):
        from yt_playlist.core.db_context import release_request_read
        release_request_read(failed=True)
        logging.getLogger(__name__).warning('Request budget exceeded for %s %s: %s',
            request.method, request.url.path, error)
        if request.method == 'GET':
            headers = {'Retry-After': '2', 'X-Read-Pending': 'true', 'Cache-Control': 'no-store'}
            if is_htmx(request):
                return Response(status_code=503, headers=headers)
            if 'application/json' in request.headers.get('Accept', ''):
                return JSONResponse({'pending': True}, status_code=503, headers=headers)
            # Recovery rendering must not perform another database read: the
            # interrupted reader has already unwound and released admission.
            return templates.TemplateResponse(request, 'read_pending.html',
                {'read_recovery': True}, status_code=503, headers=headers)
        return PlainTextResponse('Service temporarily busy.', status_code=503, headers={'Retry-After': '5'})

    from yt_playlist.providers import genres as genre_lib
    genre_lib.configure(store, read_only=True)

    ctx = Ctx(store=store, client_provider=client_provider, now_fn=now_fn,
              templates=templates, jobs=SyncJobs(), setup=setup, bridge=bridge)
    from yt_playlist.web.live_events import LiveEvents, build as build_live_events
    ctx.live_events = LiveEvents(bridge=bridge)
    if hasattr(bridge, 'add_listener'):
        bridge.add_listener(ctx.live_events.bridge_changed)
    @app.middleware('http')
    async def guest_page_scope(request, call_next):
        if (ctx.guest_profile is not None and request.method == 'GET'
                and not request.url.path.startswith(('/share', '/static', '/privacy'))
                and 'text/html' in request.headers.get('accept', '')):
            return RedirectResponse('/share', status_code=303)
        return await call_next(request)
    templates.env.globals['guest_active'] = lambda: ctx.guest_profile is not None
    ctx.radio = PlaylistRadio(ctx)
    from yt_playlist.web.first_sounds import FirstSounds
    ctx.first_sounds = FirstSounds(ctx)
    if updater is None and updatecheck.install_kind() == "flatpak":
        from yt_playlist.core.flatpak_update import FlatpakUpdater
        updater = FlatpakUpdater()
    ctx.updater = updater
    ctx.storage_maintenance = StorageMaintenance(store)
    _shell_lock = threading.Lock()
    _shell_cache = (None, None)
    _onboarding_cache = (None, False)

    def _with_reader(reader, fn):
        if reader is store:
            with store.read_view() as view:
                return fn(view)
        return fn(reader)

    def _shell_state(reader):
        def load(view):
            nonlocal _shell_cache
            epoch = store.db_epoch(view.conn)
            cached_epoch, cached_values = _shell_cache
            if epoch is not None and cached_epoch == epoch and cached_values is not None:
                return cached_values
            settings = view.settings.get_settings(
                ('early_adopter_notice', 'onboard_player_tour_dismissed', 'last_sync_at')
            )
            values = {
                'early_adopter_notice': settings.get('early_adopter_notice'),
                'player_tour_dismissed': settings.get('onboard_player_tour_dismissed') == '1',
                'last_sync_at': settings.get('last_sync_at'),
                'has_proposals': None,
            }
            if epoch is not None:
                with _shell_lock:
                    _shell_cache = (epoch, values)
            return values
        return _with_reader(reader, load)

    def _has_shell_proposals(reader):
        def check(view):
            nonlocal _shell_cache
            epoch = store.db_epoch(view.conn)
            state = _shell_state(view)
            has_proposals = state['has_proposals']
            if has_proposals is None:
                has_proposals = any(
                    view.rec_proposals.has_proposals(surface) for surface in
                    ('album_prepared', 'adaptive_group_preview'))
                if epoch is not None:
                    with _shell_lock:
                        cached_epoch, cached_values = _shell_cache
                        if cached_epoch == epoch and cached_values is not None:
                            _shell_cache = (epoch, {**cached_values, 'has_proposals': has_proposals})
            return has_proposals
        return _with_reader(reader, check)

    def maintenance_notice(reader=store, *, include_pending=False):
        status = ctx.storage_maintenance.status(include_pending=include_pending)
        if not status['banner_message'] and not status['warning'] and (
                ctx.rec_worker.preparing or ctx.enrich_worker.busy) and not _has_shell_proposals(reader):
            status['banner_message'] = 'Preparing library data. Features will appear as they are ready.'
        return status
    @app.post('/early-adopter-notice/dismiss', status_code=204)
    async def dismiss_early_adopter_notice():
        await ctx.work.to_thread(store.settings.set_setting, 'early_adopter_notice', '')

    @app.get('/storage-maintenance/status')
    def storage_maintenance_status():
        status = maintenance_notice(include_pending=True)
        return {**status, 'auth_labels': [] if status['active'] else list(ctx.auth_expired.values())}

    ctx.maintenance_status = storage_maintenance_status

    def _ws_heartbeat(page: str = ''):
        presence = getattr(app.state, '_ui_presence', None)
        if presence is not None:
            presence.heartbeat(page)
        if hasattr(ctx, 'work'):
            ctx.work.resume_idle()

    ctx.on_ws_heartbeat = _ws_heartbeat

    from yt_playlist.web.commands import include_commands
    include_commands(app, build_bridge_route(ctx), ctx.work)
    app.include_router(build_live_events(ctx, allowed_hosts=allowed))
    from yt_playlist.rec.rec_worker import RecWorker
    ctx.rec_worker = RecWorker(ctx, enabled=background_work)
    from yt_playlist.enrich.enrich_worker import EnrichWorker
    ctx.enrich_worker = EnrichWorker(ctx)                      # drains the corpus through the waterfall
    templates.env.globals["auth_expired"] = ctx.auth_expired   # same dict; mutated during sync
    from yt_playlist.rec import onboarding
    _default_initial_setup_pending = onboarding.initial_setup_pending

    def _setup_completed(reader):
        def check(view):
            nonlocal _onboarding_cache
            if onboarding.initial_setup_pending is not _default_initial_setup_pending:
                return not onboarding.initial_setup_pending(view, now_fn())
            path = view.onboarding_progress.path
            try:
                st = path.stat()
                key = (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            except OSError:
                key = None
            cached_stat, cached_complete = _onboarding_cache
            if key is not None and cached_stat == key:
                return cached_complete
            complete = not onboarding.initial_setup_pending(view, now_fn())
            if key is not None:
                _onboarding_cache = (key, complete)
            return complete
        return _with_reader(reader, check)

    def setup_pending(reader, defer=None):
        if not _setup_completed(reader):
            return True
        return bool(ctx.jobs.find_active_library()) and _shell_state(reader)['last_sync_at'] is None

    shell_checks = {
        'storage_maintenance_status': maintenance_notice,
        'initial_setup_pending': setup_pending,
        'early_adopter_notice': lambda reader: _shell_state(reader)['early_adopter_notice'],
        'player_tour_dismissed': lambda reader: _shell_state(reader)['player_tour_dismissed'],
    }
    templates.env.globals.update({name: partial(check, store) for name, check in shell_checks.items()})

    def home_shell_context(request):
        shell = getattr(request.state, 'home_shell', None)
        if shell is None:
            return {}
        # Home already holds a read session for the selected panel.
        reader, defer = shell
        return {**{name: partial(check, reader) for name, check in shell_checks.items()},
                'initial_setup_pending': partial(setup_pending, reader, defer)}

    templates.context_processors.append(home_shell_context)
    # BackgroundJobs registers sync with the sole coordinator. Connection state
    # controls whether its scheduled turn has useful work; it owns no daemon.
    app.state.ctx = ctx                                        # exposed for tests/introspection
    from yt_playlist.controllers.youtube.accounts import account_access, catalog_client
    app.state.local_music = LocalMusic(store, ctx.work, stop.is_set, now=ctx.now_fn,
        youtube=lambda: account_access(catalog_client(ctx.clients())))
    ctx.local_music = app.state.local_music
    from yt_playlist.composition.command_composition import start_custom_commands
    ctx.custom_commands = start_custom_commands(ctx)
    templates.env.globals['has_local_folders'] = app.state.local_music.has_folders
    include_commands(app, local_music_routes.build(ctx, app.state.local_music), ctx.work)
    include_commands(app, playlist_playback_routes.build(ctx), ctx.work)
    for router in build_all(ctx):
        include_commands(app, router, ctx.work)

    idle_monitor = _install_idle_shutdown(app, templates)
    # Last registration is outermost: guards, routes and template helpers all
    # inherit reader ownership. Keep SQL mutations inside coordinator commands;
    # never exempt a route to borrow the writer or add an alternate connection.
    app.add_middleware(DatabaseReadMiddleware, store=store)
    app.add_middleware(_SafeGZipMiddleware, minimum_size=1000, compresslevel=5)
    return app
