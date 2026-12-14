"""Security and boundary hardening regressions for #2251."""
from __future__ import annotations

import io
import json
import shutil
import struct
import subprocess
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from yt_playlist.controllers import spotify_library_parse as spotify_library
from yt_playlist.library import spotify_data, takeout
from yt_playlist.repos import recording_metadata, track_sources, worker_settings
from yt_playlist.web.app import create_app
from yt_playlist.web.routes import setup as setup_routes


def _spoofed_zip(members: list[tuple[str, bytes]]) -> bytes:
    """Create a valid ZIP whose local and central headers lie and claim file_size == 1."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, payload in members:
            zf.writestr(name, payload)
    raw = bytearray(buf.getvalue())
    # Patch uncompressed size in both local headers (PK\x03\x04 +22) and central directory (PK\x01\x02 +24).
    for sig, offset in ((b"PK\x03\x04", 22), (b"PK\x01\x02", 24)):
        pos = 0
        while True:
            idx = raw.find(sig, pos)
            if idx < 0:
                break
            raw[idx + offset : idx + offset + 4] = struct.pack("<I", 1)
            pos = idx + 4
    return bytes(raw)


def test_spoofed_zip_bombs_rejected_by_actual_decompressed_bytes(monkeypatch):
    # 1. Spoofed ZIP headers claiming file_size=1 are always rejected (never parsed).
    big_json = b"[" + b" " * 300 + b"]"
    with pytest.raises(takeout.TakeoutFormatError):
        takeout.maybe_unzip(_spoofed_zip([("watch-history.json", big_json)]))
    with pytest.raises(takeout.TakeoutFormatError):
        takeout._unzip_html_member(_spoofed_zip([("watch-history.html", b"<html>" + b"a" * 300 + b"</html>")]))
    with pytest.raises(spotify_library.SpotifyLibraryFormatError):
        spotify_library.load_spotify_library(
            _spoofed_zip([("Playlist1.json", json.dumps({"playlists": [{"name": "P", "items": ["x" * 300]}]}).encode())])
        )
    with pytest.raises(spotify_data.SpotifyDataFormatError):
        spotify_data._load(_spoofed_zip([("Streaming_History_Audio_0.json", big_json)]))

    # 2. Even if ZipFile.open streams more bytes than ZipInfo.file_size declared (e.g. older
    # Python/zipfile or crafted descriptors), every parser enforces actual decompressed byte caps.
    _RealZipFile = zipfile.ZipFile

    class _LyingZipFile(_RealZipFile):
        def infolist(self):
            items = super().infolist()
            for item in items:
                item.file_size = 1
            return items

        def open(self, name, mode="r", pwd=None, *, force_zip64=False):
            # Restore true size for stdlib stream extraction while infolist() lied to the header check.
            real = _RealZipFile(io.BytesIO(self.fp.getvalue()))
            return real.open(name.filename if isinstance(name, zipfile.ZipInfo) else name)

    def _valid_zip(members: list[tuple[str, bytes]]) -> bytes:
        buf = io.BytesIO()
        with _RealZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, payload in members:
                zf.writestr(name, payload)
        return buf.getvalue()

    monkeypatch.setattr(takeout.zipfile, "ZipFile", _LyingZipFile)
    monkeypatch.setattr(spotify_library.zipfile, "ZipFile", _LyingZipFile)
    monkeypatch.setattr(spotify_data.zipfile, "ZipFile", _LyingZipFile)

    monkeypatch.setattr(takeout, "_ZIP_MEMBER_CAP", 128)
    with pytest.raises(takeout.TakeoutFormatError, match="unreasonably large"):
        takeout.maybe_unzip(_valid_zip([("watch-history.json", b"[" + b" " * 300 + b"]")]))
    with pytest.raises(takeout.TakeoutFormatError, match="unreasonably large"):
        takeout._unzip_html_member(_valid_zip([("watch-history.html", b"<html>" + b"a" * 300 + b"</html>")]))

    monkeypatch.setattr(spotify_library, "_MEMBER_CAP", 200)
    monkeypatch.setattr(spotify_library, "_TOTAL_CAP", 320)
    single_over = json.dumps({"playlists": [{"name": "P", "items": ["x" * 250]}]}).encode()
    with pytest.raises(spotify_library.SpotifyLibraryFormatError, match="unreasonably large"):
        spotify_library.load_spotify_library(_valid_zip([("Playlist1.json", single_over)]))

    each_180 = json.dumps({"playlists": [{"name": "P", "description": "d" * 130, "items": []}]}).encode()
    assert 150 < len(each_180) <= 200
    with pytest.raises(spotify_library.SpotifyLibraryFormatError, match="unreasonably large"):
        spotify_library.load_spotify_library(_valid_zip([("Playlist1.json", each_180), ("Playlist2.json", each_180)]))

    monkeypatch.setattr(spotify_data, "_MEMBER_CAP", 200)
    monkeypatch.setattr(spotify_data, "_TOTAL_CAP", 320)
    with pytest.raises(spotify_data.SpotifyDataFormatError, match="unreasonably large"):
        spotify_data._load(_valid_zip([("Streaming_History_Audio_0.json", b"[" + b" " * 250 + b"]")]))

    hist_180 = b"[" + b" " * 178 + b"]"
    with pytest.raises(spotify_data.SpotifyDataFormatError, match="unreasonably large"):
        spotify_data._load(
            _valid_zip([("Streaming_History_Audio_0.json", hist_180), ("Streaming_History_Audio_1.json", hist_180)])
        )


def test_setup_multipart_uploads_enforce_streaming_byte_caps(store, monkeypatch):
    store.accounts.upsert_account("main", None, True)
    monkeypatch.setattr(setup_routes, "SPOTIFY_DATA_UPLOAD_CAP", 64)
    monkeypatch.setattr(setup_routes, "SPOTIFY_LIBRARY_UPLOAD_CAP", 64)
    monkeypatch.setattr(setup_routes, "TAKEOUT_UPLOAD_CAP", 64)
    app = create_app(store, lambda: {}, now_fn=lambda: 1000.0, background_work=False)
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    oversized = b"x" * 100
    for path in ("/import/spotify", "/import/spotify-library", "/import/takeout"):
        resp = client.post(
            path,
            files={"file": ("export.zip", oversized, "application/zip")},
            headers={"Origin": "http://127.0.0.1:8765"},
        )
        assert resp.status_code == 413, (path, resp.status_code, resp.text)


def test_host_and_origin_guards_block_dns_rebinding_and_cross_port_csrf(store):
    store.accounts.upsert_account("main", None, True)
    app = create_app(store, lambda: {}, now_fn=lambda: 1000.0, background_work=False)

    # DNS rebinding blocked on GET routes (including sensitive GET endpoints).
    for host in ("evil.example", "127.0.0.1/evil", "localhost@evil.example", "127.0.0.1:badport", ""):
        client = TestClient(app, base_url="http://127.0.0.1:8765")
        for path in ("/", "/commands/definitions", "/library/local"):
            r = client.get(path, headers={"Host": host})
            assert r.status_code == 400, (host, path, r.status_code)

    # IPv6 loopback host [::1]:8765 is parsed properly and accepted.
    ipv6_check = TestClient(app, base_url="http://127.0.0.1:8765")
    assert ipv6_check.get("/commands/definitions", headers={"Host": "[::1]:8765"}).status_code == 200

    # Cross-port loopback CSRF, null origin, malformed origin, and cross-site Sec-Fetch-Site blocked with 403.
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    for headers in (
        {"Origin": "http://127.0.0.1:9999"},
        {"Origin": "http://localhost:8765"},
        {"Referer": "http://127.0.0.1:3000/attack"},
        {"Origin": "null"},
        {"Origin": "http://[::1:80"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
    ):
        r = client.post("/settings/acoustid-key", data={"key": "secret"}, headers=headers)
        assert r.status_code == 403, (headers, r.status_code)

    # Matching scheme + host + port succeeds.
    ok = client.post(
        "/settings/acoustid-key",
        data={"key": "valid-key"},
        headers={"Origin": "http://127.0.0.1:8765", "Sec-Fetch-Site": "same-origin"},
    )
    assert ok.status_code == 204


def test_acoustid_key_rejects_oversized_or_empty_without_echoing_secret(store):
    app = create_app(store, lambda: {}, now_fn=lambda: 1000.0, background_work=False)
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    secret = "SUPER_SECRET_ACOUSTID_KEY_" + ("Z" * 300)
    r = client.post(
        "/settings/acoustid-key",
        data={"key": secret},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r.status_code == 400
    assert secret not in r.text and "SUPER_SECRET_ACOUSTID_KEY_" not in r.text
    assert r.content == b""

    empty = client.post(
        "/settings/acoustid-key",
        data={"key": "   "},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert empty.status_code == 400 and empty.content == b""


def test_sql_helpers_parameterize_and_enforce_column_allowlists(store):
    assert not hasattr(worker_settings, "increment_sql")
    with store._lock:
        store.conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('test_rev','4')")
        worker_settings.increment(store.conn, "test_rev")
        store.conn.commit()
        assert worker_settings.number(store.conn, "test_rev") == 5

    with pytest.raises(ValueError, match="Invalid track source field"):
        track_sources.write_field(store.conn, 1, "title='x', id", "v")

    with pytest.raises(ValueError, match="Invalid enrichment resolution column"):
        store.enrichment.repository.resolution_inputs(1, "genre", column="title FROM sqlite_master --")

    with pytest.raises(ValueError, match="Invalid canonical metadata field"):
        recording_metadata.reset_value(store.conn, 1, "title FROM sqlite_master --")

    with pytest.raises(ValueError, match="Invalid track source metadata field"):
        recording_metadata.audit_choice(
            store.conn, 1, 1, "bogus; DROP TABLE recordings; --",
            "user", MagicMock(kind="withdrawn"), 1000.0,
        )


def test_visualization_tooltip_sanitizes_css_classes():
    node = shutil.which("node")
    if not node:
        pytest.skip("node required")
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const listeners = {};
let tipNode = null;
const document = {
  addEventListener(type, fn) { listeners[type] = fn; },
  createElement() {
    tipNode = {
      className: '', innerHTML: '', textContent: '', style: {},
      classList: { add() {}, remove() {} },
      setAttribute() {}, addEventListener() {},
      offsetWidth: 100, offsetHeight: 50,
    };
    return tipNode;
  },
  body: { appendChild() {}, addEventListener() {} },
};
const ctx = vm.createContext({document, window: {innerWidth: 1200, innerHeight: 800, addEventListener() {}},
  setTimeout() {}, clearTimeout() {}, navigator: {}});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/visualization-tooltips.js', 'utf8'), ctx);
vm.runInContext('initVizTooltip();', ctx);
const payload = JSON.stringify({
  title: 'Safe',
  accent: 'good " onclick="alert(1)',
  rows: [{l: 'Metric', v: '10', t: 'up" onmouseover="alert(2)'}],
});
const target = {
  closest: s => s === '[data-tip]' ? target : null,
  getAttribute: () => payload,
};
listeners.mouseover({target, clientX: 50, clientY: 50});
assert(tipNode && tipNode.innerHTML.includes('vt-title good"'), tipNode?.innerHTML);
assert(!tipNode.innerHTML.includes('onclick'), tipNode.innerHTML);
assert(!tipNode.innerHTML.includes('onmouseover'), tipNode.innerHTML);
"""
    res = subprocess.run([node, "-e", script], cwd=Path(__file__).resolve().parents[1],
                         capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stderr


def test_extension_postmessage_uses_target_origin_and_rejects_foreign_origins():
    node = shutil.which("node")
    if not node:
        pytest.skip("node required")
    for rel in ("extension/content.js", "extension/nowplaying_main.js", "extension/observer_main.js"):
        source = (Path(__file__).resolve().parents[1] / rel).read_text()
        assert ', "*")' not in source and ", '*')" not in source, f"wildcard postMessage remains in {rel}"

    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const posted = [], listeners = {};
const sent = [];
const window = {
  addEventListener: (t, fn) => { listeners[t] = fn; },
  removeEventListener() {},
  postMessage: (msg, origin) => posted.push({msg, origin}),
  performance: {getEntriesByType: () => [{name: 'https://music.youtube.com/'}]},
};
const context = vm.createContext({
  window, location: {href: 'https://music.youtube.com/', origin: 'https://music.youtube.com'},
  document: {addEventListener() {}, querySelector: () => null, querySelectorAll: () => []},
  chrome: {runtime: {onMessage: {addListener(fn) { listeners.runtime = fn; }, removeListener() {}},
                     sendMessage: m => sent.push(m)}},
  URL, Intl, Date, setInterval() { return 1; }, clearInterval() {}, setTimeout() { return 1; }, clearTimeout() {},
  console: {log() {}, warn() {}},
});
vm.runInContext(fs.readFileSync('extension/content.js', 'utf8'), context);
listeners.runtime({type: 'resync-now'}, {}, () => {});
assert(posted.length >= 1 && posted.every(p => p.origin === 'https://music.youtube.com'), JSON.stringify(posted));
// Foreign origin message must be ignored by onMainMessage.
listeners.message({source: window, origin: 'https://evil.example', data: {
  __tcSensorVersion: 4, __tcSensorRevision: 28,
  __tcNow: {videoId: 'v1', title: 'Song', artist: 'Artist', paused: false, brandKnown: true, brandId: 'b',
            metadataVerified: true, videoVerified: true, outputReady: true},
}});
assert.equal(sent.length, 0, 'foreign origin window message must not be relayed');
"""
    res = subprocess.run([node, "-e", script], cwd=Path(__file__).resolve().parents[1],
                         capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stderr
