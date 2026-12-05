#!/usr/bin/env python3
"""Exercise a built image with Docker or rootless Podman, using disposable data."""
import argparse
import base64
import hashlib
import http.client
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlencode
import uuid
import wave


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=("docker", "podman"), default="docker")
    parser.add_argument("--image", required=True)
    parser.add_argument("--version", help="expected installed package version")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="tuneconsole-music-") as directory:
        music = Path(directory)
        music.chmod(0o755)
        verify(args, music)


def verify(args, music):
    name = "tuneconsole-smoke-" + uuid.uuid4().hex[:12]
    volume = name + "-data"
    fixture = music / "Fixture.wav"
    with wave.open(str(fixture), "wb") as audio:
        audio.setparams((1, 1, 8000, 0, "NONE", ""))
        audio.writeframes(bytes([144, 136, 128, 120, 112, 120, 128, 136]) * 5000)

    def run(*command, check=True):
        result = subprocess.run([args.engine, *command], text=True, capture_output=True,
                                timeout=90)
        if check and result.returncode:
            raise RuntimeError(f"{args.engine} {' '.join(command)}\n"
                               f"{result.stdout}{result.stderr}")
        # Container logs preserve the application's stdout/stderr streams separately.
        return (result.stdout + result.stderr if command[0] == "logs" else result.stdout).strip()

    def request(port, path, *, method="GET", headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            # Do not read a WebSocket stream as an HTTP body.
            body = b"" if response.status == 101 else response.read()
            return response.status, dict(response.getheaders()), body
        finally:
            conn.close()

    def start():
        run("run", "--detach", "--name", name,
            "--publish", "127.0.0.1::8765", "--volume", f"{volume}:/data",
            "--volume", f"{music}:/music:ro,z", args.image)
        address = run("port", name, "8765/tcp")
        assert address.startswith("127.0.0.1:"), address
        port = int(address.rsplit(":", 1)[1])
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                status, _, body = request(port, "/bridge/status")
                if status == 200 and "now_playing" in json.loads(body):
                    return port
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(0.25)
        raise RuntimeError("The app did not become ready within 60 seconds")

    def stop():
        run("stop", "--time", "10", name)
        code = run("inspect", "--format", "{{.State.ExitCode}}", name)
        # Uvicorn re-raises SIGTERM after completing graceful shutdown.
        assert code in ("0", "143"), f"Server did not stop cleanly: exit {code}"
        assert "Application shutdown complete." in run("logs", name), "Shutdown did not complete"
        run("rm", name)

    try:
        run("volume", "create", volume)
        port = start()
        subprocess.run([sys.executable, str(Path(__file__).parents[1] / 'mcp_smoke.py'),
                        args.engine, 'exec', '-i', name, 'yt-playlist-mcp',
                        '--url', 'http://127.0.0.1:8765'], check=True, timeout=30)
        for path, content in (("/setup", b"TuneConsole"), ("/static/favicon.svg", b"<svg")):
            status, _, body = request(port, path)
            assert status == 200 and content in body, (path, status)

        status, _, body = request(port, "/setup/local-music")
        assert status == 200 and b"where your host music folder is mounted" in body
        status, _, _ = request(port, "/setup/local-music", method="POST",
                               headers={"Content-Type": "application/x-www-form-urlencoded"},
                               body=urlencode({"folder": "/music"}))
        assert status == 303, f"Folder registration returned HTTP {status}"
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            status, _, body = request(port, "/library/local")
            media = re.search(rb"/local-audio/local-[0-9a-f]{32}", body)
            if status == 200 and media:
                break
            time.sleep(0.25)
        else:
            raise RuntimeError("Registered music did not become playable from recording review")
        media_path = media[0].decode("ascii")
        status, _, body = request(port, media_path, headers={"Range": "bytes=0-63"})
        assert status == 206 and body == fixture.read_bytes()[:64], "Local audio range did not match the fixture"
        run("exec", name, "python", "-c", """
from pathlib import Path
from yt_playlist.library.local_identification import fingerprint

with Path('/music/Fixture.wav').open('rb') as audio:
    assert fingerprint(audio, 'wav'), 'The packaged decoder could not produce a fingerprint'
""")

        info = json.loads(run("exec", name, "python", "-c", """
import importlib.metadata, json, os
from yt_playlist.core import paths, updatecheck
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN
assert os.getuid() != 0, 'The app must run as a regular user'
assert str(paths.data_dir()) == '/data'
assert str(paths.config_path()) == '/data/config.toml'
assert os.environ['YT_PLAYLIST_CONTAINER'] == '1'
assert paths.app_log_path().is_file()
assert updatecheck.is_dev_install() or updatecheck.install_kind() == 'container'
print(json.dumps({'version': importlib.metadata.version('yt-playlist'),
                  'origin': EXTENSION_ORIGIN}))
"""))
        if args.version:
            assert info["version"] == args.version, info

        run("exec", name, "python", "-c", """
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from yt_playlist.core.store import Store
from yt_playlist.repos import metadata_history

with TemporaryDirectory(prefix='enrichment-smoke-') as directory:
    store = Store(Path(directory) / 'library.db')
    with closing(store.conn):
        store.init_schema()
        queue = store.enrichment_queue
        assert queue.next_enrich_batch(5, providers=['musicbrainz']) == []
        entry = store.tracks.upsert_track('smoke-track', 'Smoke Track', 'Smoke Artist', duration_s=180)
        batch = queue.next_enrich_batch(5, providers=['musicbrainz'])
        assert [row['id'] for row in batch] == [entry], batch
        recording = store.conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (entry,)).fetchone()[0]
        binary = bytes(range(256))
        with store.conn:
            metadata_history.append(store.conn, entry, recording, 'binary_smoke', 'musicbrainz', 'select', binary, 1)
        row = store.conn.execute('SELECT typeof(value),value FROM recording_metadata_history '
                                 "WHERE entry_id=? AND field='binary_smoke'", (entry,)).fetchone()
        assert row is not None and tuple(row) == ('blob', binary), 'Binary metadata history changed'
""")

        key = base64.b64encode(uuid.uuid4().bytes).decode()
        headers = {"Connection": "Upgrade", "Upgrade": "websocket",
                   "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": key,
                   "Origin": info["origin"]}
        status, response_headers, _ = request(port, "/bridge/ws", headers=headers)
        assert status == 101, f"Extension pairing failed: HTTP {status}"
        expected = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        assert {k.lower(): v for k, v in response_headers.items()}["sec-websocket-accept"] == expected
        for origin in (None, "https://example.com"):
            rejected_headers = {k: v for k, v in headers.items() if k != "Origin"}
            if origin:
                rejected_headers["Origin"] = origin
            status, _, _ = request(port, "/bridge/ws", headers=rejected_headers)
            assert status == 403, f"Untrusted bridge origin was accepted: {origin}"

        status, _, _ = request(port, "/onboard/update/dismiss", method="POST",
                               headers={"Origin": "https://example.com"})
        assert status == 403, "Cross-site writes must remain blocked"

        run("exec", name, "python", "-c", """
from yt_playlist.core import paths
from yt_playlist.core.store import Store
store = Store(paths.db_path())
store.init_schema()
store.settings.set_setting('container_smoke', 'persisted')
(paths.backups_dir() / 'container-smoke.txt').write_text('persisted')
""")
        stop()
        port = start()
        status, _, body = request(port, media_path, headers={"Range": "bytes=40-63"})
        assert status == 206 and body == fixture.read_bytes()[40:64], (
            f"Registered audio range did not survive container replacement (HTTP {status})"
        )
        run("exec", name, "python", "-c", """
from yt_playlist.core import paths
from yt_playlist.core.store import Store
store = Store(paths.db_path())
store.init_schema()
assert store.settings.get_setting('container_smoke') == 'persisted'
assert (paths.backups_dir() / 'container-smoke.txt').read_text() == 'persisted'
assert paths.app_log_path().is_file()
""")
        stop()
        print(f"{args.engine}: {args.image} passed startup, pairing, origin guards, "
              "enrichment selection, binary metadata history, non-root storage, persistence, graceful shutdown, "
              "read-only music registration, ranged playback and fingerprinting checks")
    except BaseException:
        print(run("logs", name, check=False))
        raise
    finally:
        run("rm", "--force", name, check=False)
        run("volume", "rm", volume, check=False)


if __name__ == "__main__":
    main()
