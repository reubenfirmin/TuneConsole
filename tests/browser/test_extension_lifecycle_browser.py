"""Installed MV3 worker, real worlds/tabs/WebSocket, and persisted backend attribution.

No Google account or external network is needed. Music's private APIs and responses are
fixtures; extension APIs, world isolation, media, and backend ingestion run for real.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import io
import json
import math
from pathlib import Path
import shutil
import socket
import struct
import subprocess
from threading import Event
import time
from types import SimpleNamespace
import wave

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response
import pytest
import uvicorn

from yt_playlist.core.bridge import Bridge
from yt_playlist.composition.listening_composition import observed_layer_plays
from yt_playlist.web.routes.bridge import build
from tests.live_server import LiveServer


EXT = Path(__file__).resolve().parents[2] / "extension"
HTML = Path(__file__).with_name("fixtures") / "music_player.html"


_MUSIC_TLS_CERT = None
_FIXTURE_WAVS = None


def _fixture_wavs():
    global _FIXTURE_WAVS
    if _FIXTURE_WAVS is not None:
        return _FIXTURE_WAVS

    def wav_data(cycle):
        audio = io.BytesIO()
        with wave.open(audio, "wb") as wav:
            wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            wav.writeframes(cycle * (8000 * 30 // (len(cycle) // 2)))
        return audio.getvalue()

    silent_audio = wav_data(b"\0\0")
    tone = wav_data(struct.pack("<32h", *(int(6000 * math.sin(math.tau * i / 32)) for i in range(32))))
    _FIXTURE_WAVS = (silent_audio, tone)
    return _FIXTURE_WAVS


def _music_tls_cert():
    global _MUSIC_TLS_CERT
    if _MUSIC_TLS_CERT is not None and _MUSIC_TLS_CERT[0].is_file() and _MUSIC_TLS_CERT[1].is_file():
        return _MUSIC_TLS_CERT
    if shutil.which("openssl") is None:
        pytest.fail("OpenSSL is required for the local Music TLS fixture")
    import atexit
    import tempfile
    cert_dir = Path(tempfile.mkdtemp(prefix="tc-music-tls-"))
    atexit.register(shutil.rmtree, cert_dir, True)
    key, certificate = cert_dir / "music.key", cert_dir / "music.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", str(key), "-out", str(certificate), "-days", "1",
                    "-subj", "/CN=music.youtube.com"],
                   check=True, capture_output=True, timeout=10)
    _MUSIC_TLS_CERT = (key, certificate)
    return _MUSIC_TLS_CERT


@pytest.fixture
def installed_bridge(playwright, browser_type_launch_args, tmp_path, store, request):
    key, certificate = _music_tls_cert()
    main = next((row.id for row in store.accounts.get_accounts() if row.is_master), None)
    if main is None:
        main = store.accounts.upsert_account("main", None, True)
    brand = store.accounts.upsert_account("band", "brand-A", False)
    # Supervised journeys acquire this fixture only inside their child process.
    # Their ordinary parameter selects the same bootstrap without eagerly
    # starting a parent-process browser/backend through an indirect fixture.
    parameters = getattr(getattr(request.node, 'callspec', None), 'params', {})
    bootstrap = getattr(request, "param", parameters.get('bridge_bootstrap', 'current'))
    clients = {}
    if bootstrap == 'full_app':
        from tests.conftest import FakeClient
        # The remote account survives separate requests and backend restarts.
        # Recreating it on every lookup loses just-created playlists/readbacks.
        clients[main] = FakeClient()
    owners = ExitStack()
    request.addfinalizer(owners.close)
    backend = owners.enter_context(ExitStack())

    def start_backend(port=0):
        bridge = Bridge()
        if bootstrap == 'full_app':
            from yt_playlist.web.app import create_app
            app = create_app(store, lambda: clients, now_fn=lambda: 1, bridge=bridge)
        else:
            app = FastAPI()
            app.include_router(build(SimpleNamespace(bridge=bridge, store=store, now_fn=time.time)))
        # Keep the extension URL fixed across restarts with a fresh ASGI app and Bridge.
        listener = backend.enter_context(socket.socket())
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        backend.enter_context(LiveServer(server, sockets=[listener], startup_timeout=5))
        return bridge, server, port

    bridge, server, port = start_backend()

    # Change only the local test endpoint/permission in a copy; the source manifest and
    # production endpoint remain untouched. Retain the real unpacked extension identity.
    extension = tmp_path / "extension"
    shutil.copytree(EXT, extension, ignore=shutil.ignore_patterns("vendor"))
    config = extension / "worker" / "config.js"
    config.write_text(config.read_text().replace(":8765", f":{port}"))
    if bootstrap not in ("current", "full_app"):
        background = extension / "background.js"
        source = background.read_text().replace("receiverRevision: TC_CONFIG.receiverRevision, ", "")
        if bootstrap == "legacy_bootstrap":
            source = source.replace("revision: TC_CONFIG.sensorRevision, ", "")
        background.write_text(source)
    manifest = extension / "manifest.json"
    data = json.loads(manifest.read_text())
    data["host_permissions"] = [s.replace(":8765", f":{port}") for s in data["host_permissions"]]
    manifest.write_text(json.dumps(data))
    silent_audio, tone = _fixture_wavs()
    requests = []
    # An extension-created tab can start its first navigation before Playwright attaches
    # request interception. A local TLS origin also covers that initial browser request.

    music_app = FastAPI()
    music_content = {'render': HTML.read_text}

    @music_app.get("/fixture.wav")
    def fixture_audio(audible: bool = False):
        return Response(tone if audible else silent_audio, media_type="audio/wav")

    @music_app.post("/youtubei/v1/{endpoint:path}")
    async def fixture_api(endpoint: str, request: Request):
        requests.append({"url": str(request.url), "body": await request.json()})
        return {"fixture": True}

    @music_app.get("/{path:path}")
    def fixture_page(path: str):
        return HTMLResponse(music_content['render']())

    tls_listener = owners.enter_context(socket.socket())
    tls_listener.bind(("127.0.0.1", 0))
    tls_port = tls_listener.getsockname()[1]
    tls_server = uvicorn.Server(uvicorn.Config(music_app, log_level="warning",
                                              ssl_keyfile=str(key), ssl_certfile=str(certificate)))
    owners.enter_context(LiveServer(tls_server, sockets=[tls_listener], startup_timeout=5))
    context = None
    try:
        def launch():
            browser_context = playwright.chromium.launch_persistent_context(
                tmp_path / "profile", **{**browser_type_launch_args, "channel": "chromium"},
                # Keep Chromium's audible-tab signal while routing samples to a fake output stream.
                ignore_default_args=["--mute-audio"],
                args=[f"--disable-extensions-except={extension}", f"--load-extension={extension}",
                      "--disable-audio-output", "--autoplay-policy=no-user-gesture-required", "--ignore-certificate-errors",
                      "--no-proxy-server", f"--host-resolver-rules=MAP music.youtube.com 127.0.0.1:{tls_port}, "
                      "MAP lh3.googleusercontent.com ~NOTFOUND"],
            )
            browser_context.route("https://lh3.googleusercontent.com/**", lambda route: route.fulfill(status=204))
            browser_context.add_init_script("""(() => {
                if (typeof CSSStyleSheet === 'undefined' || !('adoptedStyleSheets' in document)) return;
                const sheet = new CSSStyleSheet();
                sheet.replaceSync('main { animation-name: none !important; }');
                document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
            })();""")
            return browser_context

        context = launch()
        context.add_cookies([{"name": "SAPISID", "value": "fixture-cookie",
                             "url": "https://music.youtube.com"}])
        worker = context.service_workers[0] if context.service_workers else context.wait_for_event("serviceworker")
        harness = SimpleNamespace(context=context, worker=worker, bridge=bridge, store=store,
                                  main=main, brand=brand, requests=requests, extension=extension,
                                  app=server.config.app, music_content=music_content, clients=clients)

        def drop_connection():
            def close():
                for connection in tuple(server.server_state.connections):
                    connection.transport.close()
            bridge._loop.call_soon_threadsafe(close)

        harness.drop_connection = drop_connection

        def eventually(predicate, message="extension condition timed out", timeout=8):
            from yt_playlist.composition import playback_feedback

            bare_bridge = bootstrap != 'full_app'
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if bare_bridge and store.playback_feedback.pending():
                    playback_feedback.drain(store)
                if predicate():
                    return
                # Pump Playwright's event loop so routed fetches and page messages progress.
                context.pages[0].wait_for_timeout(25)
            if bare_bridge and store.playback_feedback.pending():
                playback_feedback.drain(store)
            assert predicate(), message() if callable(message) else message

        harness.eventually = eventually

        def restart():
            nonlocal context
            context.close()
            assert not bridge.connected, "closing the browser must disconnect its extension"
            context = launch()
            harness.context = context
            harness.worker = context.service_workers[0] if context.service_workers else context.wait_for_event("serviceworker")
            eventually(lambda: bridge.connected, "restarted extension did not connect")

        harness.restart = restart

        def restart_backend(while_offline=None):
            nonlocal bridge, server
            backend.close()
            assert not bridge.connected
            if while_offline is not None:
                while_offline()
            bridge, server, _ = start_backend(port)
            harness.bridge = bridge
            harness.app = server.config.app
            eventually(lambda: bridge.connected,
                       "the extension did not connect to the new backend")

        harness.restart_backend = restart_backend
        eventually(lambda: bridge.connected, "installed extension did not connect")
        if bootstrap == 'full_app':
            # First install opens Home. Let it finish before each test opens
            # its own starting URL in the one available app tab.
            origin = worker.evaluate('TC_CONFIG.appOrigin')
            eventually(lambda: any(tab.url.startswith(origin + '/') for tab in context.pages))
            for tab in context.pages:
                if tab.url.startswith(origin + '/'):
                    tab.close()
        yield harness
    finally:
        if context is not None:
            context.close()


def _music(h, query="?playing=true"):
    page = h.context.new_page()
    page.goto("https://music.youtube.com/" + query)
    page.wait_for_function("window.fixture && window.__tcNowPoller")
    if "playing=true" in query:
        page.wait_for_function("!document.querySelector('video').paused")
    return page


def _sample(h, page):
    page.evaluate("fixture.sample()")
    # MAIN replies to a real isolated-world health request, even when intervals are stopped.
    tab_id = h.worker.evaluate("""async url => (await chrome.tabs.query({})).find(t => t.url === url).id""", page.url)
    assert h.worker.evaluate("id => tuneConsole.sensors.ping(id)", tab_id)["ok"]


def _plays(h):
    return h.store.history.play_events_since(0)


@pytest.mark.parametrize("installed_bridge", ["full_app"], indirect=True)
def test_connected_browser_starts_saved_now_playing_command_once(installed_bridge, tmp_path):
    from yt_playlist.core.command_log import CommandLog
    import sys

    h = installed_bridge
    h.store.tracks.observe_track_entry("command-audio", "Command song", "Command artist", now=1)
    commands = h.app.state.ctx.custom_commands
    commands.history = CommandLog(tmp_path / "command-runs.jsonl")
    commands.save({
        "name": "Observe song start",
        "argv": [sys.executable, "-c",
                 "import json,sys; print(json.load(sys.stdin)['event']['kind'])"],
        "enabled": True,
        "triggers": [{"kind": "now_playing"}],
    })

    music = _music(h, "?playing=true&v=command-audio")
    h.eventually(lambda: len(commands.history.page()["items"]) == 1,
                 "connected playback did not run the saved command", timeout=15)
    record = commands.history.page()["items"][0]
    assert record["status"] == "finished"
    assert record["exit_code"] == 0
    assert record["stdout"].strip() == "now_playing"
    assert record["event"]["playback_source"] == {
        "source": "youtube", "video_id": "command-audio"}
    assert record["track_title"] == "Command song"

    _sample(h, music)
    h.worker.evaluate("tuneConsole.playback.drained")
    assert len(commands.history.page()["items"]) == 1


def test_browser_measures_audible_listening_for_command_preview_and_stdin(installed_bridge, tmp_path):
    from yt_playlist.controllers.custom_commands import CustomCommands
    from yt_playlist.controllers.music_api import MusicAPI
    from yt_playlist.core.command_log import CommandLog
    from yt_playlist.repos.commands import CommandsRepo
    from yt_playlist.repos.music_api import MusicAPIRepo
    import sys

    h = installed_bridge
    music = _music(h, '?playing=true&v=heard-audio&audible=true')
    h.eventually(lambda: len(_plays(h)) == 1)

    def duration():
        return h.store.conn.execute('SELECT audible_s FROM play_events').fetchone()[0] or 0

    h.eventually(lambda: duration() > 0.35, 'native audio did not produce a measured listen')
    music.evaluate("document.querySelector('video').pause(); fixture.sample()")
    _sample(h, music)
    h.worker.evaluate('tuneConsole.playback.drained')
    heard = duration()
    assert 0.35 < heard < 10
    music.wait_for_timeout(350)
    music.evaluate("document.querySelector('video').currentTime = 15; fixture.sample()")
    _sample(h, music)
    assert duration() == heard, 'paused time and seeking are not listening'

    music.evaluate("async () => { const v=document.querySelector('video'); v.muted=true; await v.play(); }")
    music.wait_for_timeout(350)
    _sample(h, music)
    assert duration() == heard, 'muted media is not listening'
    music.evaluate("document.querySelector('video').muted=false; fixture.sample()")
    music.wait_for_timeout(350)
    _sample(h, music)
    h.eventually(lambda: duration() > heard)

    tab = h.worker.evaluate('''async url => (await chrome.tabs.query({})).find(t=>t.url===url).id''', music.url)
    h.worker.evaluate('id=>chrome.tabs.update(id,{muted:true})', tab)
    _sample(h, music)
    h.worker.evaluate('tuneConsole.playback.drained')
    before_muted = duration()
    music.wait_for_timeout(350)
    _sample(h, music)
    h.worker.evaluate('tuneConsole.playback.drained')
    assert duration() == before_muted, 'Chrome tab mute is also excluded'
    h.worker.evaluate('id=>chrome.tabs.update(id,{muted:false})', tab)
    _sample(h, music)  # consume the uncertain unmute boundary
    music.wait_for_timeout(350)
    _sample(h, music)
    h.eventually(lambda: duration() > before_muted)
    music.evaluate("document.querySelector('video').pause(); fixture.sample()")
    _sample(h, music)
    h.worker.evaluate('tuneConsole.playback.drained')
    final = duration()

    # Exercise the shared script projection and a real subprocess, using the
    # duration produced by the installed extension and native media above.
    recording = h.store.conn.execute('SELECT recording_id FROM play_events').fetchone()[0]
    api = MusicAPI(MusicAPIRepo(h.store), profiles=h.store.musical_profiles, tracks=h.store.tracks,
                   playlists=h.store.playlists, predictions=h.store.vibe_predictions,
                   music=SimpleNamespace(catalog={'tracks': {}, 'albums': {}, 'copies': {}}))
    from yt_playlist.core.activity import activity_for
    commands = CustomCommands(CommandsRepo(h.store), CommandLog(tmp_path / 'commands.jsonl'), api.metadata,
                              CommandsRepo(h.store).resolve, lock=h.store._lock, work=activity_for(h.store))
    capture = tmp_path / 'stdin.json'
    key = commands.save({'name': 'Read listen', 'argv': [sys.executable, '-c',
        'import pathlib,sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())', str(capture)]})
    event = commands.event('manual', recording_id=recording)
    preview = commands.preview(event)
    commands._execute('measured-listen', key, commands.definitions[key], event)
    assert json.loads(capture.read_bytes()) == preview
    assert preview['metadata']['listening'] == [{
        'timestamp': h.store.conn.execute('SELECT played_at FROM play_events').fetchone()[0],
        'duration_seconds': final}]
    assert final < 15, 'neither the seek destination nor the 30-second song length is the duration'
    assert len(_plays(h)) == 1, 'pause/mute/resume must not create additional listens'


def test_rapid_song_return_preserves_each_browser_listen(installed_bridge):
    h = installed_bridge
    music = _music(h, '?playing=true&v=return-song&audible=true')
    h.eventually(lambda: len(_plays(h)) == 1)
    music.wait_for_function("document.querySelector('video').currentTime > 0.1")
    _sample(h, music)
    first_id = music.evaluate('window.__tcNowPoller.listening.id')

    def select(video):
        music.evaluate("""id => {
            fixture.videoId = id;
            fixture.title = id === 'return-song' ? 'First song' : 'Second song';
            fixture.setBar(); fixture.setRating(); fixture.setMedia(); fixture.sample();
        }""", video)
        _sample(h, music)

    select('other-song')
    select('return-song')
    h.eventually(lambda: len(_plays(h)) == 3)
    second_id = music.evaluate('window.__tcNowPoller.listening.id')
    assert second_id != first_id
    music.wait_for_function(
        "window.__tcNowPoller.listening.seconds > 0 || document.querySelector('video').currentTime > 0.05",
        timeout=5000,
    )
    music.evaluate("document.querySelector('video').pause(); fixture.sample()")
    _sample(h, music)
    h.worker.evaluate('tuneConsole.playback.drained')
    def _return_rows():
        return h.store.conn.execute(
            "SELECT played_at,browser_listen_id,audible_s FROM play_events "
            "WHERE video_id='return-song' ORDER BY played_at,id").fetchall()
    h.eventually(lambda: len(_return_rows()) == 2 and all((row['audible_s'] or 0) > 0 for row in _return_rows()))
    rows = _return_rows()
    assert len(rows) == 2
    assert 0 < rows[1]['played_at'] - rows[0]['played_at'] < 2
    assert [row['browser_listen_id'] for row in rows] == [first_id, second_id]
    assert all(row['audible_s'] > 0 for row in rows)


def test_completed_song_replayed_in_same_queue_is_two_listens(installed_bridge):
    from yt_playlist.rec.group_viz import listening_windows

    h = installed_bridge
    h.store.tracks.upsert_track('same-song', 'First song', 'Recording artist', None, 30)
    music = _music(h, '?playing=true&v=same-song&audible=true')
    h.eventually(lambda: len(_plays(h)) == 1)
    music.evaluate("""async () => {
      const video = document.querySelector('ytmusic-player video');
      video.loop = false;
      video.src = URL.createObjectURL(await (await fetch(video.currentSrc)).blob());
      await video.play();
    }""")
    music.wait_for_function("document.querySelector('video').readyState >= 2")
    _sample(h, music)
    music.locator('ytmusic-player video').evaluate('video => { video.currentTime = 29.5; }')
    music.wait_for_function("document.querySelector('video').ended", timeout=10000)
    h.eventually(lambda: any(row['kind'] == 'ended' and
        json.loads(row['payload'] or '{}').get('outputEnded') is True
        for row in h.store.player_events.player_events_since(0)))
    assert len(_plays(h)) == 1

    music.get_by_role('button', name='Play or pause', exact=True).click()
    music.wait_for_function("!document.querySelector('video').paused && !document.querySelector('video').ended")
    _sample(h, music)
    h.eventually(lambda: len(_plays(h)) == 2)
    assert [row['video_id'] for row in _plays(h)] == ['same-song', 'same-song']
    assert [row['playlist_ytm_id'] for row in _plays(h)] == ['PL_fixture', 'PL_fixture']
    display = listening_windows(h.store, time.time(), None)
    assert (display['now']['heard'], display['session']['heard']) == (2, 2)


def test_same_song_new_queue_start_preserves_both_sources(installed_bridge):
    from yt_playlist.rec.group_viz import listening_windows

    h = installed_bridge
    video_id = 'queue-song1'
    h.store.tracks.upsert_track(video_id, 'First song', 'Recording artist', None, 30)
    h.store.playlists.set_playlist_group('PL_generated', 'Generated')
    h.store.playlists.mark_generated_playlist('PL_generated')
    music = _music(h, '?playing=true&v=queue-song1&audible=true')
    h.eventually(lambda: len(_plays(h)) == 1)
    music.wait_for_function("document.querySelector('video').currentTime > 0.5")
    _sample(h, music)
    music.evaluate("""window.__nativeStarts = [];
      window.addEventListener('message', event => {
        if (event.data?.__tcPlayer?.kind === 'native-playing')
          window.__nativeStarts.push(event.data.__tcPlayer);
      });""")
    music.evaluate("fixture.playlist = 'PL_metadata'; fixture.sample()")
    h.eventually(lambda: h.bridge.now_playing and
                 h.bridge.now_playing.get('playlist_ytm_id') == 'PL_metadata')
    assert len(_plays(h)) == 1

    music.evaluate("""async () => {
      const video = document.querySelector('video');
      fixture.playlist = 'PL_generated';
      video.pause();
      video.currentTime = 0;
      await video.play();
    }""")
    h.eventually(lambda: len(_plays(h)) == 2,
                 message=lambda: str(music.evaluate('window.__nativeStarts')))
    assert [(row['playlist_ytm_id'], row['is_generated']) for row in h.store.conn.execute(
        'SELECT playlist_ytm_id,is_generated FROM play_events ORDER BY played_at'
    )] == [('PL_fixture', 0), ('PL_generated', 1)]
    display = listening_windows(h.store, time.time(), None)
    assert (display['now']['heard'], display['session']['heard']) == (2, 2)


@pytest.mark.parametrize("installed_bridge", ["full_app"], indirect=True)
def test_full_browser_restart_preserves_radio_resume_and_space_controls_native_media(installed_bridge):
    from playwright.sync_api import expect
    from tests.home_fixture_support import returning_listener
    from tests.test_playlist_mirroring import MirrorClient, settle_mirror

    h = installed_bridge
    returning_listener(h.store, "radio")
    tid = h.store.tracks.observe_track_entry("saved-video", "First song", "Recording artist", now=1)
    rec = h.store.tracks.recording_for_source("saved-video")
    track = h.store.radio_catalog.details(["saved-video"])["saved-video"]
    local_id = h.store.playlists.create_device_playlist(
        "Radio Session · Saved", [(tid, rec, None)], account_id=h.brand, generated=True, now=1)
    mirror = MirrorClient()
    assert settle_mirror(h.store.youtube, local_id, {h.brand: mirror}) == "confirmed"
    remote_id = h.store.playlists.get_playlist(local_id).provider_playlist_id
    state = dict(version=2, phase="playing", playlist=None, local_id=local_id, app_owned=True,
                 identity=None, title="Radio Session · Saved", episode_id="recovery-episode", started_at=1,
                 tracks=[track], heard=[track], position=0, furthest=0, transition=0, choices={},
                 fingerprint="installed-browser-recovery", directions=None)
    _, revision = h.store.radio_checkpoints.load()
    h.store.radio_checkpoints.save(json.dumps(state), expected=revision)
    origin = h.worker.evaluate("TC_CONFIG.appOrigin")
    before = h.context.new_page()
    before.goto(origin + "/#radio")
    expect(before.locator('[data-radio-position="0"]').first).to_be_visible(timeout=8000)
    old_connection = h.bridge._conn_id
    old_worker = h.worker

    # This closes the browser process, every document and its MV3 worker. Relaunch
    # the same profile while retaining only the backend's durable checkpoint.
    h.restart()
    assert before.is_closed()
    assert h.worker is not old_worker
    assert h.bridge._conn_id != old_connection
    assert h.worker.evaluate("chrome.runtime.getManifest().manifest_version") == 3
    # This case verifies audible resume. The default fixture contains silence,
    # which correctly cannot confirm output even when its media clock advances.
    h.music_content['render'] = lambda: HTML.read_text().replace("params.get('audible') === 'true'", "true")
    # Relaunching Chromium reloads the unpacked extension, which opens Home.
    h.eventually(lambda: any(tab.url.startswith(origin + '/') for tab in h.context.pages))
    page = next(tab for tab in h.context.pages if tab.url.startswith(origin + '/'))
    page.set_viewport_size({"width": 1440, "height": 1000})
    page.goto(origin + "/#radio")
    history_play = page.locator('[data-radio-position="0"]').first
    expect(history_play).to_be_visible(timeout=8000)
    card = page.locator(".global-now-playing")
    assert len(h.worker.evaluate("tuneConsole.tabs.list()")) == 0

    report = Path("build/test-reports/1153")
    report.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(report / "1153-full-browser-restart-resume.png"))
    with h.context.expect_page() as opened:
        history_play.click()
    music = opened.value
    music.wait_for_url(f"**/watch?v=saved-video&list={remote_id}*")
    music.wait_for_function("window.fixture && window.__tcNowPoller")
    music.wait_for_function("!document.querySelector('video').paused")
    _sample(h, music)
    h.eventually(lambda: (h.bridge.now_playing or {}).get("video_id") == "saved-video"
                 and (h.bridge.now_playing or {}).get("paused") is False)
    expect(card.get_by_role("button", name="Pause", exact=True)).to_be_enabled()

    page.locator("body").click(position={"x": 8, "y": 8})
    page.keyboard.press("Space")
    music.wait_for_function("document.querySelector('video').paused")
    _sample(h, music)
    h.eventually(lambda: (h.bridge.now_playing or {}).get("paused") is True)
    expect(card.get_by_role("button", name="Play", exact=True)).to_be_enabled()
    expect(card.locator(".hs-eq")).to_be_hidden()

    page.keyboard.press("Space")
    music.wait_for_function("!document.querySelector('video').paused")
    _sample(h, music)
    h.eventually(lambda: (h.bridge.now_playing or {}).get("paused") is False)
    h.eventually(lambda: (h.bridge.now_playing or {}).get("output_ready") is True)
    expect(card.get_by_role("button", name="Pause", exact=True)).to_be_enabled()
    expect(card.locator(".hs-now-title")).to_have_text("First song")
    assert page.evaluate("window.playbackStatus.progress().videoId") == "saved-video"
    assert h.bridge.now_playing["playlist_ytm_id"] == remote_id
    h.eventually(lambda: len(_plays(h)) == 1)
    assert (_plays(h)[0]['video_id'], _plays(h)[0]['account_id']) == ('saved-video', h.brand)
    page.screenshot(path=str(report / "1153-full-browser-restart-playing.png"))


@pytest.mark.parametrize("installed_bridge", ["full_app"], indirect=True)
@pytest.mark.parametrize("account", ["main", "brand"])
def test_native_like_reaches_now_playing_after_the_player_update(installed_bridge, monkeypatch, account):
    from playwright.sync_api import expect

    h = installed_bridge
    video = "listen00123"
    if account == "main":
        h.music_content["render"] = lambda: HTML.read_text().replace(
            "params.get('brand') || 'brand-A'", "params.get('brand') || ''")
    h.store.tracks.upsert_track(video, "First song", "Recording artist", duration_s=30)
    music = _music(h, f"?v={video}&playing=true&audible=true")
    _sample(h, music)
    h.eventually(lambda: len(_plays(h)) == 1)
    page = h.context.new_page()
    sockets = []
    page.on("websocket", lambda socket: sockets.append(socket) if socket.url.endswith("/live/ws") else None)
    page.goto(h.worker.evaluate("TC_CONFIG.appOrigin") + "/artists")
    heart = page.locator(".global-now-playing").get_by_role("button", name="Like", exact=True)
    expect(heart).to_have_attribute("aria-pressed", "false")

    # Let the player report its change before the worker can save the rating.
    release = Event()
    apply = h.store.playback_feedback.apply_observation

    def delayed_rating(row, prepare, project):
        if row["kind"] == "player" and row["body"].get("kind") == "rate":
            assert release.wait(10)
        return apply(row, prepare, project)

    monkeypatch.setattr(h.store.playback_feedback, "apply_observation", delayed_rating)
    try:
        music.locator("#button-shape-like button").click()
        _sample(h, music)
        h.eventually(lambda: h.bridge.now_playing.get("likeStatus") == "LIKE")
        expect(heart).to_have_attribute("aria-pressed", "false")
    finally:
        release.set()
    account_id = getattr(h, account)
    h.eventually(lambda: (h.store.tracks.item_rating(account_id, video) or {}).get("status") == "LIKE")
    expect(heart).to_have_attribute("aria-pressed", "true")
    assert len(sockets) == 1 and not sockets[0].is_closed()
    assert len(_plays(h)) == 1


@pytest.mark.parametrize("installed_bridge", ["full_app"], indirect=True)
def test_native_like_updates_now_playing_across_next_track_and_large_payload(installed_bridge):
    from playwright.sync_api import expect

    h = installed_bridge
    first, second = "listen00123", "listen00123-next"
    for vid, title in ((first, "First song"), (second, "Second song")):
        h.store.tracks.upsert_track(vid, title, "Recording artist", duration_s=30)
    music = _music(h, f"?v={first}&playing=true&audible=true")
    _sample(h, music)
    h.eventually(lambda: len(_plays(h)) == 1)
    page = h.context.new_page()
    page.goto(h.worker.evaluate("TC_CONFIG.appOrigin") + "/artists")
    heart = page.locator(".global-now-playing").get_by_role("button", name="Like", exact=True)
    expect(heart).to_have_attribute("aria-pressed", "false")

    # Advance natively to a second consecutive track without reloading the extension,
    # then send a >4KB Innertube Like payload (context header before target.videoId).
    music.evaluate("fixture.title = 'Second song';")
    music.locator(".next-button button").click()
    _sample(h, music)
    h.eventually(lambda: (h.bridge.now_playing or {}).get("video_id") == second)
    expect(page.locator(".global-now-playing")).to_contain_text("Second song")
    expect(heart).to_have_attribute("aria-pressed", "false")

    music.evaluate("""async videoId => {
      const resp = await fetch('/youtubei/v1/like/like?key=fixture', {
        method: 'POST',
        body: JSON.stringify({
          context: {client: {padding: 'x'.repeat(5000)}},
          target: {videoId},
        }),
      });
      if (resp.ok) { fixture.setRating('LIKE'); }
    }""", second)
    h.eventually(lambda: (h.store.tracks.item_rating(h.brand, second) or {}).get("status") == "LIKE")
    expect(heart).to_have_attribute("aria-pressed", "true")


def test_worlds_delayed_metadata_and_ratings_keep_account_and_video_identity(installed_bridge):
    h = installed_bridge
    page = _music(h, "?playing=true&known=false")
    _sample(h, page)
    h.eventually(lambda: h.bridge.now_playing is not None)
    assert _plays(h) == [], "unknown account must not persist as the main account"
    page.evaluate("fixture.known = true; fixture.sample()")
    h.eventually(lambda: len(_plays(h)) == 1)
    assert _plays(h)[0]["account_id"] == h.brand
    assert _plays(h)[0]["video_id"] == "first"
    assert h.bridge.now_playing["thumbnail"] == "https://lh3.googleusercontent.com/album-art"
    page.evaluate("fixture.setRating('DISLIKE'); fixture.sample()")
    h.eventually(lambda: h.store.tracks.item_rating(h.brand, "first") is not None)
    assert h.store.tracks.item_rating(h.brand, "first")["status"] == "DISLIKE"

    # Player changes before MediaSession, the player bar, and the rating target catch up.
    page.evaluate("fixture.videoId = 'second'; fixture.title = 'Second song'; fixture.sample()")
    h.eventually(lambda: h.bridge.now_playing.get("video_id") == "second")
    assert len(_plays(h)) == 1
    page.evaluate("fixture.setBar(); fixture.setMedia(); fixture.sample()")
    h.eventually(lambda: len(_plays(h)) == 2)
    assert h.store.tracks.item_rating(h.brand, "second") is None
    page.evaluate("fixture.setRating('LIKE'); fixture.sample()")
    h.eventually(lambda: h.store.tracks.item_rating(h.brand, "second") is not None)
    assert h.store.tracks.item_rating(h.brand, "second")["status"] == "LIKE"
    assert h.store.tracks.item_rating(h.brand, "first")["status"] == "DISLIKE"
    assert h.store.tracks.item_rating(h.main, "second") is None
    assert [(p["video_id"], p["account_id"]) for p in _plays(h)] == [
        ("first", h.brand), ("second", h.brand)]






def test_extension_reload_reconnect_and_throttled_main_repair_preserve_playback(installed_bridge):
    h = installed_bridge
    page = _music(h)
    h.eventually(lambda: len(_plays(h)) == 1)
    page.evaluate("window.documentToken = 'same document'; window.__tcNowPoller.stop()")
    page.wait_for_timeout(50)
    # Age only the first stale ping across the 10s freshness threshold, then
    # restore sendMessage so the post-reinjection probe verifies a fresh MAIN sensor.
    report = h.worker.evaluate("""async () => {
        const sendMessage = chrome.tabs.sendMessage.bind(chrome.tabs);
        let aged = false;
        chrome.tabs.sendMessage = async (tabId, msg, ...rest) => {
            const reply = await sendMessage(tabId, msg, ...rest);
            if (!aged && msg?.type === 'sensor-ping' && reply?.ok && typeof reply.mainAgeMs === 'number') {
                aged = true;
                chrome.tabs.sendMessage = sendMessage;
                return {...reply, mainAgeMs: reply.mainAgeMs + 10000};
            }
            return reply;
        };
        try {
            return await tuneConsole.sensors.probe();
        } finally {
            chrome.tabs.sendMessage = sendMessage;
        }
    }""")
    assert report["healthy"]
    assert report["reinjectedTabs"] == 1
    assert report["reloadedTabs"] == 0
    assert page.evaluate("documentToken") == "same document"

    # Stop interval ticks only: the explicit MAIN handshake must still sample immediately.
    page.evaluate("""() => {
        const interval = window.setInterval;
        window.setInterval = () => 0;
        window.__tcNowPoller.stop();
        window.__tcNowPoller = null;
        window.originalInterval = interval;
    }""")
    h.worker.evaluate("tuneConsole.sensors.injectAll()")
    assert h.worker.evaluate("tuneConsole.sensors.probe()")["healthy"]
    page.evaluate("fixture.title = 'While throttled'; fixture.setBar(); fixture.setMedia()")
    _sample(h, page)
    h.eventually(lambda: h.bridge.now_playing.get('title') == 'While throttled')
    assert page.evaluate("!document.querySelector('video').paused")

    connection_id = h.bridge._conn_id
    h.drop_connection()
    h.eventually(lambda: h.bridge.connected and h.bridge._conn_id != connection_id,
                 "worker did not reconnect after the real socket dropped")
    h.eventually(lambda: (h.bridge.now_playing or {}).get("video_id") == "first",
                 "reconnected worker did not restore the playing track")
    assert len(_plays(h)) == 1

    # Actual MV3 reload destroys the worker and invalidates isolated contexts. Its install
    # lifecycle installs fresh sensors into the still-playing, existing Music document.
    manager = h.context.new_page()
    manager.goto("chrome://extensions/")
    manager.locator("#devMode").click()
    manifest_path = h.extension / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    version = manifest["version"].split(".")
    version[-1] = str(int(version[-1]) + 1)
    manifest["version"] = ".".join(version)
    manifest_path.write_text(json.dumps(manifest))
    with h.context.expect_event("serviceworker") as replacement:
        manager.locator("extensions-item").filter(has_text="TuneConsole").locator("#dev-reload-button").click()
    h.worker = replacement.value
    manager.close()
    h.eventually(lambda: h.worker.evaluate("tuneConsole.transport.connected"))
    h.eventually(lambda: h.worker.evaluate("tuneConsole.sensors.probe()")["healthy"])
    assert page.evaluate("documentToken") == "same document"
    assert page.evaluate("!document.querySelector('video').paused")
    # Sensor health can precede backend ingestion. Wait past the DOM fallback,
    # whose album artwork does not identify the playing video.
    h.eventually(lambda: (h.bridge.now_playing or {}).get("video_id") == "first",
                 "reloaded extension did not restore the playing track")
    assert len(_plays(h)) == 1, "reconnect must not duplicate persisted plays"
    assert h.bridge.now_playing["video_id"] == "first"


def test_multiple_tabs_control_routing_navigation_and_removal(installed_bridge):
    h = installed_bridge
    owner = _music(h, "?playing=true&v=owner")
    h.eventually(lambda: len(_plays(h)) == 1)
    browsing = _music(h, "?v=browsing")
    _sample(h, browsing)
    # Native Chrome audible flags can lag; send ordered samples before selecting controls.
    _sample(h, owner)
    h.worker.evaluate("tuneConsole.playback.drained")
    h.bridge.send_control({"type": "playpause", "action": "pause"})
    owner.wait_for_function("document.querySelector('video').paused")
    assert owner.evaluate("fixture.clicks") == ["playpause"]
    assert browsing.evaluate("fixture.clicks") == []
    owner.goto("https://music.youtube.com/?playing=true&v=after_navigation")
    owner.wait_for_function("window.__tcNowPoller && !document.querySelector('video').paused")
    _sample(h, owner)
    h.eventually(lambda: any(p["video_id"] == "after_navigation" for p in _plays(h)))
    owner.close()
    h.eventually(lambda: h.worker.evaluate("tuneConsole.playback.pickTab().then(t => t?.url)") == browsing.url)
    h.bridge.send_control({"type": "playpause", "action": "play"})
    browsing.wait_for_function("!document.querySelector('video').paused")
    h.eventually(lambda: any(p["video_id"] == "browsing" for p in _plays(h)))
    assert browsing.evaluate("fixture.clicks") == ["playpause"]


def test_radio_launch_dispatches_in_the_loaded_tab_and_traces_playback(installed_bridge, caplog):
    import logging

    h = installed_bridge
    caplog.set_level(logging.INFO, logger='yt_playlist.web.routes.bridge')
    for path in ('native', 'injection-rejected', 'ignored'):
        prior = f'prior-{path}'
        starting = f'starting-song-{path}'
        launch_id = f'loaded-radio-test-{path}'
        music = _music(h, f'?playing=true&v={prior}')
        try:
            h.eventually(lambda: any(play['video_id'] == prior for play in _plays(h)))
            if path in ('native', 'ignored'):
                music.evaluate('''handle => {
                  const app = document.createElement('ytmusic-app');
                  app.polymerController = {};
                  document.body.append(app);
                  if (!handle) return;
                  app.addEventListener('yt-navigate', event => {
                    const {watchEndpoint, commandMetadata} = event.detail.endpoint;
                    window.nativeWatch = watchEndpoint;
                    history.pushState({}, '', commandMetadata.webCommandMetadata.url);
                    fixture.videoId = watchEndpoint.videoId;
                    fixture.playlist = watchEndpoint.playlistId;
                    fixture.setBar(); fixture.setMedia(); fixture.sample();
                  });
                }''', path == 'native')
            elif path == 'injection-rejected':
                h.worker.evaluate('''video => {
                  globalThis.__origExecuteScript = chrome.scripting.executeScript.bind(chrome.scripting);
                  chrome.scripting.executeScript = details => details.args?.[0]?.includes(video)
                    ? Promise.reject(new Error('MAIN-world injection unavailable')) : globalThis.__origExecuteScript(details);
                }''', starting)
            target = f'https://music.youtube.com/watch?playing=true&v={starting}&list=PL_radio'
            h.bridge.send_control({'type': 'navigate', 'url': target, 'radioLaunchId': launch_id})
            music.wait_for_url(target, wait_until='load')
            if path == 'ignored':
                music.wait_for_function('window.fixture && window.__tcNowPoller')
                _sample(h, music)
            h.eventually(lambda: any(play['video_id'] == starting and play['playlist_ytm_id'] == 'PL_radio'
                                     for play in _plays(h)))
            h.eventually(lambda: any(launch_id in record.getMessage() and 'stage=playing' in record.getMessage()
                                     for record in caplog.records))
            assert len(h.worker.evaluate('tuneConsole.tabs.list()')) == 1
            if path == 'native':
                assert music.evaluate('window.nativeWatch') == {'videoId': starting, 'playlistId': 'PL_radio'}
            if path == 'ignored':
                h.eventually(lambda: any(launch_id in record.getMessage() and
                                         'stage=recovery action=confirmed-native' in record.getMessage()
                                         for record in caplog.records),
                             'foreground startup recovery did not confirm native playback')
            trace = [record.getMessage() for record in caplog.records if launch_id in record.getMessage()]
            assert sum('stage=websocket_sent' in entry for entry in trace) == 1
            method = 'loaded-tab' if path in ('native', 'ignored') else 'tab-update'
            assert sum(f'stage=browser method={method}' in entry for entry in trace) == 1
            assert sum('stage=playing' in entry and 'source=media-' in entry for entry in trace) == 1
            recovery = [entry for entry in trace if 'stage=recovery' in entry]
            version = h.worker.evaluate('chrome.runtime.getManifest().version')
            assert all(entry.endswith(f'extension_version={version}') for entry in recovery)
            if path == 'ignored':
                actions = [entry.split('action=')[1].split()[0] for entry in recovery]
                assert actions[:2] == ['navigate', 'activate']
                assert 'confirmed-native' in actions[2:]
                assert all(action.startswith('confirmed-') for action in actions[2:])
            elif path == 'native':
                assert len(recovery) == 1 and 'action=confirmed-' in recovery[0]
        finally:
            if path == 'injection-rejected':
                h.worker.evaluate('''() => {
                  if (globalThis.__origExecuteScript) {
                    chrome.scripting.executeScript = globalThis.__origExecuteScript;
                    delete globalThis.__origExecuteScript;
                  }
                }''')
            music.close()
            h.eventually(lambda: len(h.worker.evaluate('tuneConsole.tabs.list()')) == 0)


@pytest.mark.parametrize('missing_play', [True])
def test_playlist_continuation_recovers_a_paused_track_without_switching_tabs(installed_bridge, monkeypatch, missing_play):
    h = installed_bridge
    successor = 'successor01'
    if missing_play:
        from yt_playlist.library import live_plays

        prior_tid = h.store.tracks.upsert_track('prior', 'First song', 'Recording artist', None, 30)
        succ_tid = h.store.tracks.upsert_track(successor, 'Successor', 'Artist', None, 30)
        pl_id = h.store.playlists.upsert_playlist(h.brand, 'PL_session', 'On Air', 2, '', time.time())
        h.store.playlists.set_playlist_tracks(pl_id, [prior_tid, succ_tid])
        h.store.playlists.mark_generated_playlist('PL_session')
        h.store.radio_checkpoints.remember_playlists(['PL_session'], h.brand)
        handle = live_plays.handle_play_event

        def observe(ctx, msg, now):
            if msg.get('videoId') == successor and msg.get('nativeRadioStart') is not True:
                return False
            return handle(ctx, msg, now)

        monkeypatch.setattr(live_plays, 'handle_play_event', observe)
    music = _music(h, '?playing=true&v=prior&list=PL_session')
    h.eventually(lambda: any(play['video_id'] == 'prior' for play in _plays(h)))
    view = h.context.new_page()
    view.goto('data:text/html,<title>TuneConsole view</title>')
    view.bring_to_front()
    host = h.worker.evaluate('new URL(TC_CONFIG.bridgeUrl).host')
    tab_ids = h.worker.evaluate('''async music => {
      const tabs = await chrome.tabs.query({});
      const musicTab = tabs.find(tab => tab.url === music);
      const viewTab = tabs.find(tab => tab.windowId === musicTab.windowId && tab.active);
      if (!viewTab || viewTab.id === musicTab.id) throw new Error('Test view must start active');
      globalThis.activatedTabs = [];
      chrome.tabs.onActivated.addListener(({tabId}) => activatedTabs.push(tabId));
      return {music: musicTab.id, view: viewTab.id};
    }''', music.url)

    target = f'https://music.youtube.com/watch?v={successor}&list=PL_session&audible=true'
    response = h.context.request.post(f'http://{host}/play', data={'url': target, 'continuation': True})
    assert response.json() == {'ok': True}
    music.wait_for_url(target)
    music.wait_for_function("!document.querySelector('video').paused && document.querySelector('video').currentTime > .05")
    h.eventually(lambda: any(play['video_id'] == successor for play in _plays(h)))
    exit_event, = h.store.player_events.player_events_since(0, kind='bye')
    assert exit_event['video_id'] == 'prior' and exit_event['playlist_ytm_id'] == 'PL_session'
    observed = observed_layer_plays(h.store, time.time())
    assert len(observed.today) == 2
    assert observed.current == observed.today
    assert h.worker.evaluate('id => chrome.tabs.get(id).then(tab => tab.active)', tab_ids['view'])
    assert tab_ids['music'] not in h.worker.evaluate('activatedTabs')

    music.goto('https://music.youtube.com/watch?v=fresh&list=PL_other&playing=true')
    h.eventually(lambda: any(play['video_id'] == 'fresh' for play in _plays(h)))
    observed = observed_layer_plays(h.store, time.time())
    assert len(observed.current) == 1
    assert len(observed.today) == 3


@pytest.mark.parametrize("control", ["app", "native"])
def test_next_recovers_when_only_the_selected_row_changes(installed_bridge, control):
    h = installed_bridge
    music = _music(h, "?playing=true&v=Voyance&list=PL_radio")
    music.evaluate("""() => {
        fixture.prepareNext('FirstSleep');
        const state = document.querySelector('ytmusic-player-queue').queue.store.store.getState().queue;
        const row = id => ({playlistPanelVideoRenderer: {videoId: id}});
        state.items.unshift(row('previous'));
        state.items.push(row('UniversalTraveler'));
        state.items[2].playlistPanelVideoRenderer.navigationEndpoint.watchEndpoint.index = 2;
        fixture.selection = () => state.selectedItemIndex;
        fixture.presses = 0;
        window.addEventListener('tc-next-result', e => {
            if (e.detail.status === 'accepted') fixture.presses++;
        });
        const selectOnly = () => { state.selectedItemIndex = 2; fixture.sample(); };
        document.querySelector('.next-button button').onclick = () => { fixture.presses++; selectOnly(); };
        document.querySelector('ytmusic-app').addEventListener('yt-navigate', event => {
            event.stopImmediatePropagation();
            const watch = event.detail.endpoint.watchEndpoint;
            fixture.watchCommands.push(watch);
            selectOnly();
            if (fixture.allowPlayback) {
                fixture.videoId = watch.videoId;
                fixture.setBar(); fixture.setMedia(); fixture.sample();
            }
        }, true);
    }""")
    _sample(h, music)
    frame = {"type": "radio-session", "playlist": "PL_radio",
             "videoIds": ["previous", "Voyance", "FirstSleep", "UniversalTraveler"],
             "advanceFrom": {"indices": [0, 1, 2], "brandId": "brand-A"}}
    h.bridge.send_control(frame)
    music.wait_for_function("window.__tcRadioSession.inspect().expected?.videoIds[1] === 'Voyance'")
    for count in (1, 2):
        if control == "app":
            h.bridge.send_control({"type": "next", "videoId": "Voyance", "brandId": "brand-A"})
        else:
            music.locator(".next-button button").click()
        music.wait_for_function("n => fixture.presses >= n && fixture.selection() === 2", arg=count, timeout=5000)
        # An ordinary publication can arrive between the two accepted requests.
        h.bridge.send_control(frame)
    music.wait_for_function("fixture.videoId === 'Voyance' && !document.querySelector('video').paused")
    music.evaluate('fixture.allowPlayback = true')
    music.wait_for_function("fixture.videoId === 'FirstSleep'", timeout=8000)
    h.eventually(lambda: (h.bridge.now_playing or {}).get('video_id') == 'FirstSleep')
    commands = music.evaluate('fixture.watchCommands')
    assert commands and all(w == {'videoId': 'FirstSleep', 'playlistId': 'PL_radio', 'index': 2}
                            for w in commands)
    music.evaluate("fixture.sample()")
    music.wait_for_timeout(2300)
    assert music.evaluate('fixture.watchCommands') == commands


@pytest.mark.parametrize("stop", [True, False], ids=["stop", "replacement"])
def test_pending_next_cannot_cross_a_queue_change(installed_bridge, stop):
    h = installed_bridge
    music = _music(h, "?playing=true&v=first&list=PL_radio")
    music.evaluate("""() => {
        fixture.prepareNext('stale');
        document.querySelector('ytmusic-app').polymerController = null;
        fixture.nextRequests = [];
        window.addEventListener('tc-next', e => fixture.nextRequests.push(e.detail), {capture: true});
    }""")
    _sample(h, music)
    frame = {"type": "radio-session", "playlist": "PL_radio", "videoIds": ["first", "chosen"],
             "advanceFrom": {"indices": [0], "brandId": "brand-A"}}
    h.bridge.send_control(frame)
    music.wait_for_function("window.__tcRadioSession.inspect().expected?.videoIds[1] === 'chosen'")
    h.bridge.send_control({"type": "next", "videoId": "first", "brandId": "brand-A"})
    music.wait_for_function("fixture.nextRequests.length")
    if stop:
        h.bridge.send_control({"type": "radio-session", "stop": True})
        music.wait_for_function("!window.__tcRadioSession.inspect().expected")
    else:
        h.bridge.send_control({**frame, "videoIds": ["first", "replacement"]})
        music.wait_for_function("window.__tcRadioSession.inspect().expected?.videoIds[1] === 'replacement'")
    music.evaluate("document.querySelector('ytmusic-app').polymerController = {}")
    h.eventually(lambda: h.worker.evaluate(
        "async () => !(await chrome.storage.local.get('next-intent'))['next-intent']"),
        lambda: music.evaluate("({requests:fixture.nextRequests, commands:fixture.watchCommands})"))
    assert music.evaluate('fixture.videoId') == 'first'
    assert music.evaluate('fixture.watchCommands') == []
    assert music.evaluate('fixture.clicks') == []


def test_dislike_rates_via_api_and_skips_the_radio_queue(installed_bridge):
    h = installed_bridge
    owner = _music(h, "?playing=true&v=radio-song&list=PL_radio")
    owner.evaluate("fixture.prepareNext('radio-song-next')")
    h.eventually(lambda: len(_plays(h)) == 1)
    _sample(h, owner)
    h.bridge.send_control({
        "type": "rate-song", "videoId": "radio-song", "rating": "DISLIKE",
        "context": {"client": {"clientName": "WEB_REMIX"}, "user": {"onBehalfOfUser": "brand-A"}},
    })
    h.bridge.send_control({
        "type": "next", "videoId": "radio-song", "brandId": "brand-A", "ratingAdvance": True,
    })
    h.eventually(lambda: (h.bridge.now_playing or {}).get("video_id") == "radio-song-next")
    h.eventually(lambda: any(
        req["url"].endswith("/youtubei/v1/like/dislike") and req["body"].get("target", {}).get("videoId") == "radio-song"
        for req in h.requests
    ))
    assert owner.evaluate("fixture.clicks") == []
    assert owner.evaluate("fixture.watchCommands") == [
        {"videoId": "radio-song-next", "playlistId": "PL_radio", "index": 1}]
    assert owner.evaluate("fixture.playlist") == "PL_radio"
    h.bridge.send_control({"type": "next", "videoId": "radio-song"})
    _sample(h, owner)
    assert owner.evaluate("fixture.clicks") == []
    assert owner.evaluate("fixture.watchCommands.length") == 1


@pytest.mark.parametrize("first,hold_document", [
    pytest.param("launch", False, id="launch"),
    pytest.param("launch", True, id="launch-loading"),
    pytest.param("fetch", True, id="fetch-loading"),
])
def test_library_fetch_and_launch_share_one_real_tab_and_deliver_each_request(
        installed_bridge, first, hold_document):
    h = installed_bridge
    target = "https://music.youtube.com/?playing=true&v=launched&list=PL_launch"
    document_requested, allow_document = Event(), Event()

    def render_loading_music():
        document_requested.set()
        assert allow_document.wait(timeout=15), "test did not release the Music document"
        return HTML.read_text()

    if hold_document:
        h.music_content['render'] = render_loading_music
        # Observe real handler entry without replacing readiness, navigation, or fetches.
        h.worker.evaluate("""() => {
            globalThis.libraryOverlap = {reads: 0, launches: 0};
            const handle = tuneConsole.requests.handle;
            tuneConsole.requests.handle = (...args) => {
                libraryOverlap.reads++;
                return handle(...args);
            };
            const stage = tuneConsole.playback.stageNavigate;
            tuneConsole.playback.stageNavigate = (...args) => {
                libraryOverlap.launches++;
                return stage(...args);
            };
        }""")
    with ThreadPoolExecutor(max_workers=2) as pool:
        def fetch(index):
            return h.bridge.execute("POST", "https://music.youtube.com/youtubei/v1/browse",
                                    {"request": index}, timeout=8)

        try:
            if first == "launch":
                h.bridge.send_control({"type": "navigate", "url": target})
                if hold_document:
                    h.eventually(document_requested.is_set, "launch did not start loading Music")
            futures = [pool.submit(fetch, index) for index in (1, 2)]
            if hold_document:
                h.eventually(lambda: h.worker.evaluate('libraryOverlap.reads') == 2,
                             "both library reads did not reach the extension")
                h.eventually(document_requested.is_set, "library reads did not start loading Music")
                assert not any(future.done() for future in futures), {
                    'order': first,
                    'responses': [future.result() if future.done() else None for future in futures],
                    'requests': h.requests, 'tabs': h.worker.evaluate('chrome.tabs.query({})'),
                }
                assert h.requests == []
            if first == "fetch":
                h.bridge.send_control({"type": "navigate", "url": target})
            if hold_document:
                h.eventually(lambda: h.worker.evaluate('libraryOverlap.launches') == 1,
                             "launch did not reach the extension")
        finally:
            allow_document.set()
        h.eventually(lambda: all(f.done() for f in futures), "library requests did not finish")
        results = [future.result() for future in futures]
        assert [result[0] for result in results] == [200, 200], {
            'order': first, 'hold_document': hold_document,
            'responses': results, 'requests': h.requests,
            'tabs': h.worker.evaluate('chrome.tabs.query({})'),
        }
    tabs = h.worker.evaluate("tuneConsole.tabs.list()")
    assert len(tabs) == 1
    assert tabs[0]["url"] == target
    deliveries = [r["body"]["request"] for r in h.requests]
    assert set(deliveries) == {1, 2}
    assert all(deliveries.count(index) <= 2 for index in (1, 2))
    diagnostics = [(p.url, p.evaluate("window.fixture && ({id:fixture.videoId, "
                                    "paused:document.querySelector('video').paused})"))
                   for p in h.context.pages]
    h.eventually(lambda: len(_plays(h)) == 1, lambda:
                 f"launch play missing: plays={_plays(h)}, now={h.bridge.now_playing}, "
                 f"health={h.bridge.sensor_health}, tabs={tabs}, pages={diagnostics}")
    assert _plays(h)[0]["video_id"] == "launched"
    assert _plays(h)[0]["playlist_ytm_id"] == "PL_launch"
    assert _plays(h)[0]["account_id"] == h.brand


def test_launch_resumes_only_interrupted_library_pages(installed_bridge, monkeypatch):
    h = installed_bridge
    url = "https://music.youtube.com/youtubei/v1/browse"
    target = "https://music.youtube.com/?playing=true&v=launched&list=PL_launch"
    release = Event()
    held = []
    respond = Response.__call__

    async def hold_first_replies(response, scope, receive, send):
        if scope["path"] == "/youtubei/v1/browse" and len(held) < 2:
            held.append(response.status_code)
            await asyncio.to_thread(release.wait, 10)
        await respond(response, scope, receive, send)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(h.bridge.execute, "POST", url, {"browseId": "FEmusic_liked_playlists"}, timeout=8)
        h.eventually(first.done)
        assert first.result()[0] == 200
        tab, = h.worker.evaluate("tuneConsole.tabs.list()")
        monkeypatch.setattr(Response, "__call__", hold_first_replies)
        reads = [pool.submit(h.bridge.execute, "POST", url, {"continuation": token}, timeout=12)
                 for token in ("songs", "playlists")]
        try:
            h.eventually(lambda: held == [200, 200], "both replies must be in flight before launch")
            assert not any(read.done() for read in reads)
            h.bridge.send_control({"type": "navigate", "url": target})
            h.eventually(lambda: any(play["video_id"] == "launched" for play in _plays(h)),
                         "playback waited for the library reads")
        finally:
            release.set()
        h.eventually(lambda: all(read.done() for read in reads))
        replies = [read.result() for read in reads]
        assert [reply[0] for reply in replies] == [200, 200], replies
        assert all(json.loads(reply[1]) == {"fixture": True} for reply in replies)
    assert [t["id"] for t in h.worker.evaluate("tuneConsole.tabs.list()")] == [tab["id"]]
    assert sorted(r["body"].get("continuation", "") for r in h.requests) == [
        "", "playlists", "playlists", "songs", "songs"]
