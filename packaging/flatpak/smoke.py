"""Check an installed candidate on a disposable CI user, without opening a host browser."""
import argparse
import base64
from contextlib import contextmanager
import html
import http.client
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlencode
import uuid
import wave

APP = "com.tuneconsole.TuneConsole"

IDENTITY_PROBE = """
import importlib.metadata as m, json, os
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN
from yt_playlist.core import destination_schema, updatecheck
from yt_playlist.core.migrations import schema_definition
from yt_playlist.core.migrations import regular
from yt_playlist.core.migrations.registry import MIGRATIONS
assert os.environ.get('FLATPAK_ID') == 'com.tuneconsole.TuneConsole'
assert updatecheck.is_dev_install() or updatecheck.install_kind() == 'flatpak'
definition = destination_schema.definition()
assert definition['numbered_history'] == [[item.version,item.name] for item in MIGRATIONS]
assert definition['regular_history'] == [[item.version,item.name] for item in regular.CHANGES]
assert all(path.is_file() for path in schema_definition.DEFINITIONS)
print(json.dumps({'version':m.version('yt-playlist'),'origin':EXTENSION_ORIGIN}))
"""


def check(version, launch, *, music, installed=True):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    def inside(code):
        try:
            return subprocess.run(launch("python3") + ["-c", code],
                                  check=True, capture_output=True, text=True, timeout=120).stdout.strip()
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(
                f"Flatpak probe failed ({exc.returncode}): {exc.cmd!r}\n{exc.stdout}\n{exc.stderr}"
            ) from exc

    info = json.loads(inside(IDENTITY_PROBE))
    assert info["version"] == version, info
    exported_version = inside("""
import xml.etree.ElementTree as ET
print(ET.parse('/app/share/metainfo/com.tuneconsole.TuneConsole.metainfo.xml').find('releases/release').get('version'))
""")
    assert exported_version == version, (exported_version, version)
    if installed:
        origin = subprocess.run(["flatpak", "info", "--user", "--show-origin", APP],
                                check=True, capture_output=True, text=True).stdout.strip()
        assert origin, "Bundle did not configure an application update origin"

    def request(path, headers=None, *, method="GET", body=None):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, b"" if response.status == 101 else response.read()
        finally:
            connection.close()

    fixture = music / "Fixture.wav"
    with wave.open(str(fixture), "wb") as audio:
        audio.setparams((1, 1, 8000, 0, "NONE", ""))
        audio.writeframes(bytes([144, 136, 128, 120, 112, 120, 128, 136]) * 5000)
    inside(f"""
import os
from pathlib import Path
from yt_playlist.library.local_identification import fingerprint
fixture = Path({str(fixture)!r})
assert not os.access(fixture, os.W_OK), 'Music folder access must be read-only'
with fixture.open('rb') as audio:
    assert fingerprint(audio, 'wav'), 'The packaged decoder could not produce a fingerprint'
""")

    @contextmanager
    def server(*, music_allowed=True):
        process = subprocess.Popen(launch("yt-playlist", music_allowed=music_allowed) + ["--port", str(port)],
                                   start_new_session=True)
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError("Packaged server exited before becoming ready")
                try:
                    if request("/bridge/status")[0] == 200:
                        break
                except (OSError, http.client.HTTPException):
                    pass
                time.sleep(.2)
            else:
                raise RuntimeError("Packaged server did not become ready")
            yield
        finally:
            # The Flatpak build wrapper can exit without forwarding a signal.
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        assert process.returncode in (0, -signal.SIGTERM, 128 + signal.SIGTERM), process.returncode

    with server():
        subprocess.run([sys.executable, str(Path(__file__).parents[1] / "mcp_smoke.py"),
                        *launch("yt-playlist-mcp"), "--url", f"http://127.0.0.1:{port}"],
                       check=True, timeout=30)
        if installed:
            status, guide = request("/mcp")
            assert status == 200, f"MCP guide returned HTTP {status}"
            config = re.search(r'<pre x-ref="config"><code>(.*?)</code></pre>',
                               guide.decode(), re.DOTALL)
            assert config, "The installed MCP guide has no copyable client configuration"
            companion = json.loads(html.unescape(config[1]))["mcpServers"]["tuneconsole"]
            assert companion["command"] == "flatpak"
            assert companion["args"] == ["run", "--command=yt-playlist-mcp", APP,
                                         "--url", f"http://127.0.0.1:{port}"]
            subprocess.run([sys.executable, str(Path(__file__).parents[1] / "mcp_smoke.py"),
                            companion["command"], *companion["args"]],
                           check=True, timeout=30)
        status, page = request("/setup")
        assert status == 200 and b"TuneConsole" in page
        headers = {"Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13",
                   "Sec-WebSocket-Key": base64.b64encode(uuid.uuid4().bytes).decode(), "Origin": info["origin"]}
        assert request("/bridge/ws", headers)[0] == 101
        headers["Origin"] = "https://example.com"
        assert request("/bridge/ws", headers)[0] == 403
        status, _ = request("/setup/local-music", {"Content-Type": "application/x-www-form-urlencoded"},
                            method="POST", body=urlencode({"folder": str(music)}))
        assert status == 303, f"Folder registration returned HTTP {status}"
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            status, page = request("/library/local")
            # The current Local table keeps playback data on the track row and
            # renders title and duration in separate cells.
            row = re.search(rb'<tr class="srow" data-mixed-tracks=\'([^\']+)\'[^>]*>(.*?)</tr>',
                            page, re.DOTALL)
            if (status == 200 and row and b'Fixture' in row[2]
                    and b'<td class="num mono col-length"><div class="track-cell">0:05</div></td>' in row[2]):
                break
            time.sleep(.25)
        else:
            raise RuntimeError("The registered WAV and its decoded duration did not appear in Library > Local")
        entry, = json.loads(row[1])
        media_id = entry['localId']
        assert re.fullmatch(r'local-[0-9a-f]{32}', media_id), media_id
        assert entry['mediaUrl'] == f'/local-audio/{media_id}'
        status, body = request(f"/local-audio/{media_id}", {"Range": "bytes=0-63"})
        assert status == 206 and body == fixture.read_bytes()[:64], "Local audio range did not match the fixture"

        inside("""
from contextlib import closing
from yt_playlist.core import paths
from yt_playlist.core.store import Store
store = Store.open_current(paths.db_path())
with closing(store.conn):
    store.settings.set_setting('flatpak_smoke', 'persisted')
    assert paths.app_log_path().is_file()
""")
    inside(f"""
from contextlib import closing
from yt_playlist.core import paths
from yt_playlist.core.store import Store
store = Store.open_current(paths.db_path())
with closing(store.conn):
    assert store.settings.get_setting('flatpak_smoke') == 'persisted'
    source = store.conn.execute('''SELECT local_root,local_path,local_present,available,duration_s
                                   FROM track_sources WHERE source_type='local' AND local_id=?''',
                                ({media_id!r},)).fetchone()
    assert source is not None, 'Registered media ID was not stored as a local source'
    assert source['local_root'] == {str(music)!r}
    assert source['local_path'] == {str(fixture)!r}
    assert source['local_present'] == 1 and source['available'] == 1
    assert source['duration_s'] == 5
""")
    with server():
        status, body = request(f"/local-audio/{media_id}", {"Range": "bytes=64-127"})
        assert status == 206 and body == fixture.read_bytes()[64:128], (
            f"Registered music did not play after Flatpak restart (HTTP {status})"
        )
    with server(music_allowed=False):
        status, page = request("/setup/local-music")
        assert status == 200 and b'Restore folder access in Flatpak' in page
        assert b'TuneConsole still has permission to read it' in page
        assert request(f"/local-audio/{media_id}")[0] == 404
    with server():
        status, _ = request("/setup/local-music", {"Content-Type": "application/x-www-form-urlencoded"},
                            method="POST", body=urlencode({"folder": str(music)}))
        assert status == 303, f"Folder registration after restoring grant returned HTTP {status}"
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            status, page = request("/setup/local-music")
            if status == 200 and b"Folder scanned." in page:
                break
            time.sleep(.25)
        else:
            raise RuntimeError("Music folder did not recover after restoring its access grant")
        status, body = request(f"/local-audio/{media_id}", {"Range": "bytes=64-127"})
        assert status == 206 and body == fixture.read_bytes()[64:128]
    print(f"Flatpak {version} passed startup, external music registration, playback, fingerprinting, restart and grant recovery.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version")
    parser.add_argument("--build-dir", type=Path, help="Check a local build without installing it")
    parser.add_argument("--data-dir", type=Path, help="Disposable storage for a local build check")
    args = parser.parse_args()
    if args.build_dir and not args.data_dir:
        parser.error("--build-dir requires --data-dir")
    with TemporaryDirectory(prefix="tuneconsole-flatpak-") as directory:
        workspace = Path(directory).resolve()
        music = workspace / "music"
        music.mkdir()
        data = args.data_dir.resolve() if args.data_dir else workspace / "profile"
        data.mkdir(parents=True, exist_ok=True)
        profile = [f"--filesystem={data}", f"--env=YT_PLAYLIST_HOME={data}"]

        def grants(music_allowed):
            folder = f"--filesystem={music}:ro" if music_allowed else f"--nofilesystem={music}"
            return [folder, *profile]

        # Sandbox children must not outlive the check or retain its captured pipes.
        if args.build_dir:
            def launch(command, *, music_allowed=True):
                return ["flatpak", "build", "--runtime", "--readonly", "--die-with-parent", "--share=network",
                        *grants(music_allowed), str(args.build_dir.resolve()), command]
        else:
            def launch(command, *, music_allowed=True):
                return ["flatpak", "run", "--user", "--die-with-parent", *grants(music_allowed),
                        f"--command={command}", APP]
        check(args.version, launch, music=music, installed=not args.build_dir)


if __name__ == "__main__":
    main()
