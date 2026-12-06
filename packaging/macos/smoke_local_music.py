"""Exercise the frozen server with a disposable folder outside the app."""

from argparse import ArgumentParser
from html import unescape
from http.client import HTTPConnection
import json
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlencode
import wave


def fixture_entry(page):
    """Find this fixture's duration and playback data in the same rendered row."""
    for row in re.finditer(rb'<tr\b([^>]*)>(.*?)</tr>', page, re.DOTALL):
        if not re.search(rb'class="ptitle"[^>]*>\s*Fixture\s*</', row[2]):
            continue
        if not re.search(rb'<td class="[^"]*\bcol-length\b[^"]*">\s*'
                         rb'<div class="track-cell">0:05</div>', row[2]):
            continue
        playback = re.search(rb"\bdata-mixed-tracks=(['\"])(.*?)\1", row[1], re.DOTALL)
        if playback is None:
            continue
        entry, = json.loads(unescape(playback[2].decode('utf-8')))
        media_id = entry['localId']
        assert re.fullmatch(r'local-[0-9a-f]{32}', media_id), "Invalid local media ID"
        assert entry['source'] == 'local', "Fixture did not have a local playback source"
        assert entry['mediaUrl'] == f'/local-audio/{media_id}', "Unexpected local media URL"
        return entry
    return None


def check(port, app, music, *, media_id=None):
    def request(path, *, method="GET", headers=None, body=None):
        connection = HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    fixture = music / "Fixture.wav"
    if media_id is None:
        music.mkdir()
        with wave.open(str(fixture), "wb") as audio:
            audio.setparams((1, 1, 8000, 0, "NONE", ""))
            audio.writeframes(bytes([144, 136, 128, 120, 112, 120, 128, 136]) * 5000)
        fixture.chmod(0o444)
        music.chmod(0o555)
        status, _, _ = request("/setup/local-music", method="POST",
                            headers={"Content-Type": "application/x-www-form-urlencoded"},
                            body=urlencode({"folder": str(music)}))
        assert status == 303, f"Folder registration returned HTTP {status}"

    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        status, _, page = request("/library/local")
        entry = fixture_entry(page) if status == 200 else None
        if entry:
            break
        time.sleep(.25)
    else:
        raise RuntimeError("The packaged scanner did not find the WAV with its decoded duration")
    if media_id is not None:
        assert entry['localId'] == media_id, "The local source ID changed after restart"

    status, headers, body = request(entry['mediaUrl'], headers={"Range": "bytes=64-127"})
    assert status == 206 and body == fixture.read_bytes()[64:128], "Audio range did not match the fixture"
    headers = {key.lower(): value for key, value in headers.items()}
    assert headers['content-range'] == f'bytes 64-127/{fixture.stat().st_size}', "Incorrect audio byte range"
    assert headers['content-length'] == '64', "Incorrect audio range length"
    assert headers['content-type'].split(';')[0] in ('audio/wav', 'audio/x-wav'), "Incorrect WAV content type"

    if media_id is None:
        tools = app / "Contents/Frameworks/audio-tools"
        with fixture.open("rb") as audio:
            fd = audio.fileno()
            duration = subprocess.run([
                str(tools / "ffprobe"), "-v", "error", "-protocol_whitelist", "file",
                "-f", "wav", "-i", f"/dev/fd/{fd}", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
            ], capture_output=True, check=True, timeout=5, pass_fds=(fd,)).stdout
            assert float(duration) == 5, "Bundled ffprobe did not decode the five-second fixture"
            audio.seek(0)
            pcm = subprocess.run([
                str(tools / "ffmpeg"), "-v", "error", "-nostdin", "-protocol_whitelist", "file",
                "-f", "wav", "-i", f"/dev/fd/{fd}", "-map", "0:a:0", "-t", "120",
                "-ac", "1", "-ar", "11025", "-f", "s16le", "pipe:1",
            ], capture_output=True, check=True, timeout=30, pass_fds=(fd,)).stdout
        fingerprint = subprocess.run([
            str(tools / "fpcalc"), "-format", "s16le", "-rate", "11025", "-channels", "1", "-plain", "-",
        ], input=pcm, capture_output=True, check=True, timeout=5).stdout.strip()
        assert re.fullmatch(rb"[A-Za-z0-9_-]+", fingerprint), "Bundled fpcalc did not produce a fingerprint"
    return entry['localId']


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('port', type=int)
    parser.add_argument('app', type=Path)
    parser.add_argument('music', type=Path)
    parser.add_argument('--media-id', help='Check the existing source after restart without registering it again')
    args = parser.parse_args()
    print(check(args.port, args.app.resolve(), args.music.resolve(), media_id=args.media_id))
