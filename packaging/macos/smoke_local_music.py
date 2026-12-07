"""Exercise the frozen server with a disposable folder outside the app."""

from argparse import ArgumentParser
from pathlib import Path
import re
import subprocess
import sys

_PACKAGING_ROOT = str(Path(__file__).resolve().parents[1])
if _PACKAGING_ROOT not in sys.path:
    sys.path.insert(0, _PACKAGING_ROOT)
from local_music_smoke import fixture_entry, register_and_verify_local_music, write_fixture_wav


def check(port, app, music, *, media_id=None):
    fixture = music / "Fixture.wav"
    if media_id is None:
        fixture = write_fixture_wav(music, read_only=True)

    entry = register_and_verify_local_music(
        port,
        music,
        fixture,
        media_id=media_id,
        range_start=64,
        range_end=127,
        check_headers=True,
    )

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
    return entry["localId"]


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int)
    parser.add_argument("app", type=Path)
    parser.add_argument("music", type=Path)
    parser.add_argument("--media-id", help="Check the existing source after restart without registering it again")
    args = parser.parse_args()
    print(check(args.port, args.app.resolve(), args.music.resolve(), media_id=args.media_id))
