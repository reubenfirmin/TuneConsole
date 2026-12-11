import argparse
import logging
import os
import socket
import threading
import time
import uvicorn
import webbrowser
from pathlib import Path
from yt_playlist.core import logsetup, paths


class AppServer(uvicorn.Server):
    def handle_exit(self, sig, frame):
        # Stop read-only workers before Uvicorn waits for SSE requests and closes
        # the extension socket. Already-running mutations retain normal draining.
        ctx = getattr(getattr(self.config.app, "state", None), "ctx", None)
        if ctx is not None:
            ctx.work.close_admission()
        super().handle_exit(sig, frame)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog="yt-playlist",
        description="Local web tool to dedupe, merge, and prune YouTube Music playlists across "
                    "YouTube brand identities.",
        epilog=f"Config and credentials live in {paths.config_path().parent} "
               f"(override the location with YT_PLAYLIST_HOME). Data is stored in "
               f"{paths.data_dir()}.")
    parser.add_argument("--host", default="127.0.0.1",
                        help="interface to bind (default: 127.0.0.1, loopback only)")
    parser.add_argument("--port", type=int, default=8765,
                        help="port to listen on (default: 8765)")
    parser.add_argument("--reload", action="store_true",
                        help="dev: auto-restart the server when source files change "
                             "(needs the dev extras for watchfiles)")
    parser.add_argument("--open", action="store_true", dest="open_browser",
                        help="open the app in your default web browser once the server is up "
                             "(used by the packaged Linux/macOS launchers)")
    parser.add_argument("--exit-on-idle", action="store_true", dest="exit_on_idle",
                        help="shut down when the UI tab closes (used by the packaged launchers, "
                             "which have no terminal to Ctrl-C or window to quit)")
    parser.add_argument("--wait-for-port", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def _wait_for_port(host, port, *, timeout=30):
    """Restart handoff: wait for the old listener to close before constructing the new app."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.2):
                pass
        except ConnectionRefusedError:
            return
        except OSError as exc:
            raise SystemExit(f"Cannot check restart address {host}:{port}: {exc}") from exc
        time.sleep(0.2)
    raise SystemExit("The previous TuneConsole process did not stop; restart cancelled.")

def build_app(*, updater=None):
    """Construct the ASGI app from on-disk config. Importable so uvicorn --reload can re-import it."""
    started = time.perf_counter()
    from yt_playlist.core.bridge import Bridge
    from yt_playlist.composition.store import Store
    from yt_playlist.composition.runtime import Runtime
    from yt_playlist.web.app import create_app
    imported = time.perf_counter()

    # Both server paths below pass log_config=None. Uvicorn's default logging config
    # sets propagate=False on the `uvicorn` and `uvicorn.access` loggers, which strands their
    # records (including the traceback for any request that 500s) on uvicorn's own stderr
    # handler, which is /dev/null in the packaged builds. Declining that config lets them reach
    # the root handlers logsetup installs, so they land in app.log.
    logsetup.configure()
    # Install the egress guard before anything can make a network call: from here on every
    # server-side HTTP request is allowlisted and logged (see yt_playlist.egress, read at /network).
    from yt_playlist import egress
    egress.install()
    guarded = time.perf_counter()
    store = Store(paths.db_path())
    opened = time.perf_counter()
    store.init_schema()
    admitted = time.perf_counter()
    config_path = paths.config_path()
    runtime = Runtime(store, config_path)
    runtime.load()
    configured = time.perf_counter()
    if not runtime.configured:
        logging.getLogger(__name__).warning("no usable config yet. Open /setup to finish setup")
    # One Bridge instance shared by the extension WebSocket route and the runtime's client
    # provider, so both sides talk to the same in-process connection.
    bridge = Bridge()
    runtime.bridge = bridge
    app = create_app(store, runtime.clients, now_fn=time.time, setup=runtime, bridge=bridge,
                     updater=updater)
    finished = time.perf_counter()
    logging.getLogger(__name__).info(
        'Startup build: imports=%.3fs guard=%.3fs store=%.3fs schema=%.3fs '
        'runtime=%.3fs app=%.3fs total=%.3fs',
        imported - started, guarded - imported, opened - guarded, admitted - opened,
        configured - admitted, finished - configured, finished - started)
    return app

def _print_bridge_banner(host, port):
    """Print the bridge address at startup. The extension authenticates by its origin and connects
    automatically, so there is nothing to paste; this is just here so the port is visible."""
    display_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    print(f"\nTuneConsole bridge: ws://{display_host}:{port}/bridge/ws "
          f"(install the extension; it connects automatically)\n")

def _open_browser_when_ready(host, port):
    """Wait (briefly) for the server to accept connections, then open it in the default browser.
    Runs in a daemon thread so it never blocks or delays shutdown."""
    target = "127.0.0.1" if host in ("0.0.0.0", "") else host
    for _ in range(150):                        # up to ~15s; the server is usually up in well under 1s
        try:
            with socket.create_connection((target, port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.1)
    webbrowser.open(f"http://{target}:{port}/")

def _already_running(host, port):
    """True if our app is already serving on host:port. Checks the bridge-status endpoint's shape so
    we don't mistake some other server for ours."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/bridge/status", timeout=0.6) as r:
            return r.status == 200 and b'"now_playing"' in r.read(256)
    except Exception:
        return False


def _cancel_pending_shutdown(host, port):
    """Poke the running instance's heartbeat so that, if its tab was just closed and it is inside the
    idle-shutdown grace, it cancels the pending shutdown and stays up for the tab we are about to
    open. Without this, a quick relaunch can open a tab just as the old process exits -> the browser
    shows "127.0.0.1 refused to connect". Harmless (404, ignored) when the instance isn't running
    with --exit-on-idle, since /heartbeat only exists then."""
    import urllib.request
    try:
        urllib.request.urlopen(
            urllib.request.Request(f"http://{host}:{port}/heartbeat", method="POST"), timeout=0.6
        ).read()
    except Exception:
        pass


def main(argv=None, *, updater=None, server_callback=None):
    # Before anything that can fail: _already_running() and _cancel_pending_shutdown() both do
    # I/O, and the packaged builds have no console to raise on.
    started = time.perf_counter()
    logsetup.configure()
    logging.getLogger(__name__).info('Startup launcher entered')
    args = parse_args(argv)
    parsed = time.perf_counter()
    if args.exit_on_idle:
        os.environ["YT_PLAYLIST_EXIT_ON_IDLE"] = "1"
    target = "127.0.0.1" if args.host in ("0.0.0.0", "") else args.host
    if args.wait_for_port:
        _wait_for_port(target, args.port)
    port_ready = time.perf_counter()
    # Relaunched from the app menu while already running? Don't crash with EADDRINUSE — just open the
    # existing instance's tab and exit.
    running = args.open_browser and _already_running(target, args.port)
    probed = time.perf_counter()
    logging.getLogger(__name__).info('Startup admission: parse=%.3fs port_wait=%.3fs '
                                      'existing_probe=%.3fs total=%.3fs existing=%s',
                                      parsed - started, port_ready - parsed, probed - port_ready,
                                      probed - started, running)
    if running:
        _cancel_pending_shutdown(target, args.port)   # it may be mid-idle-shutdown; keep it up for the tab
        print(f"TuneConsole is already running on {target}:{args.port} — opening it in your browser.")
        webbrowser.open(f"http://{target}:{args.port}/")
        return
    if args.reload:
        # The reloader runs the app in a child process that re-imports this module on change,
        # so it needs an import string + factory, not an already-built app object. Watch only
        # src/ to avoid churning on node_modules/.venv. build_app() runs again in that child
        # process, so nothing account-specific needs to be computed here.
        src_dir = str(Path(__file__).resolve().parent.parent)
        if args.open_browser:
            threading.Thread(target=_open_browser_when_ready, args=(args.host, args.port), daemon=True).start()
        _print_bridge_banner(args.host, args.port)
        uvicorn.run("yt_playlist.__main__:build_app", factory=True, reload=True,
                    reload_dirs=[src_dir], host=args.host, port=args.port,
                    timeout_graceful_shutdown=2, log_config=None)
    else:
        app = build_app(updater=updater)
        if args.open_browser:
            threading.Thread(target=_open_browser_when_ready, args=(args.host, args.port), daemon=True).start()
        _print_bridge_banner(args.host, args.port)
        # bound graceful shutdown so a Ctrl-C lands promptly even with an open sync SSE stream
        server = AppServer(uvicorn.Config(
            app, host=args.host, port=args.port, timeout_graceful_shutdown=2, log_config=None))
        if server_callback is not None:
            server_callback(server)
        server.run()

if __name__ == "__main__":
    main()
