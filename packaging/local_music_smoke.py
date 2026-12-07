"""Shared local-music WAV fixture, /library/local verification, and byte-range checks."""
from html import unescape
import http.client
import json
from pathlib import Path
import re
import time
from urllib.parse import urlencode
import wave


def write_fixture_wav(directory, *, filename="Fixture.wav", read_only=False):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    fixture = directory / filename
    with wave.open(str(fixture), "wb") as audio:
        audio.setparams((1, 1, 8000, 0, "NONE", ""))
        audio.writeframes(bytes([144, 136, 128, 120, 112, 120, 128, 136]) * 5000)
    if read_only:
        fixture.chmod(0o444)
        directory.chmod(0o555)
    return fixture


def http_request(port, path, *, method="GET", headers=None, body=None, timeout=3):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        # Do not read a WebSocket stream as an HTTP body.
        payload = b"" if response.status == 101 else response.read()
        return response.status, dict(response.getheaders()), payload
    finally:
        connection.close()


def fixture_entry(page):
    """Find this fixture's duration and playback data in the same rendered row."""
    for row in re.finditer(rb"<tr\b([^>]*)>(.*?)</tr>", page, re.DOTALL):
        if not re.search(rb'class="ptitle"[^>]*>\s*Fixture\s*</', row[2]):
            continue
        if not re.search(
            rb'<td class="[^"]*\bcol-length\b[^"]*">\s*'
            rb'<div class="track-cell">0:05</div>',
            row[2],
        ):
            continue
        playback = re.search(rb"\bdata-mixed-tracks=(['\"])(.*?)\1", row[1], re.DOTALL)
        if playback is None:
            continue
        entry, = json.loads(unescape(playback[2].decode("utf-8")))
        media_id = entry["localId"]
        assert re.fullmatch(r"local-[0-9a-f]{32}", media_id), "Invalid local media ID"
        assert entry["source"] == "local", "Fixture did not have a local playback source"
        assert entry["mediaUrl"] == f"/local-audio/{media_id}", "Unexpected local media URL"
        return entry
    return None


def register_and_verify_local_music(
    port,
    folder,
    fixture,
    *,
    media_id=None,
    range_start=0,
    range_end=63,
    timeout=15.0,
    check_headers=False,
):
    if media_id is None:
        status, _, _ = http_request(
            port,
            "/setup/local-music",
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=urlencode({"folder": str(folder)}),
        )
        assert status == 303, f"Folder registration returned HTTP {status}"

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status, _, page = http_request(port, "/library/local")
        entry = fixture_entry(page) if status == 200 else None
        if entry:
            break
        time.sleep(0.25)
    else:
        raise RuntimeError("The packaged scanner did not find the WAV with its decoded duration")
    if media_id is not None:
        assert entry["localId"] == media_id, "The local source ID changed after restart"

    status, headers, body = http_request(
        port, entry["mediaUrl"], headers={"Range": f"bytes={range_start}-{range_end}"}
    )
    expected = Path(fixture).read_bytes()[range_start : range_end + 1]
    assert status == 206 and body == expected, "Local audio range did not match the fixture"
    if check_headers:
        lower = {key.lower(): value for key, value in headers.items()}
        size = Path(fixture).stat().st_size
        assert lower["content-range"] == f"bytes {range_start}-{range_end}/{size}", "Incorrect audio byte range"
        assert lower["content-length"] == str(len(expected)), "Incorrect audio range length"
        assert lower["content-type"].split(";")[0] in ("audio/wav", "audio/x-wav"), "Incorrect WAV content type"
    return entry
