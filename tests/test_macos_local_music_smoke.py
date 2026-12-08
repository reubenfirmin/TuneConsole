"""Keep the macOS package probe aligned with real Local pages and media delivery."""
from html import escape
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import shutil
import stat
import subprocess

import pytest
import uvicorn

from tests.live_server import LiveServer
from yt_playlist.composition.store import Store
from yt_playlist.web.app import create_app


ROOT = Path(__file__).parents[1]
spec = spec_from_file_location('macos_local_smoke', ROOT / 'packaging/macos/smoke_local_music.py')
smoke = module_from_spec(spec)
spec.loader.exec_module(smoke)
MEDIA_ID = 'local-' + 'a' * 32
ENTRY = {'source': 'local', 'localId': MEDIA_ID, 'mediaUrl': f'/local-audio/{MEDIA_ID}'}


def row(title='Fixture', duration='0:05', entry=ENTRY):
    playback = f"data-mixed-tracks='{escape(json.dumps([entry]), quote=True)}'" if entry else ''
    return (f'<tr class="srow" {playback}>'
            f'<td><strong class="ptitle" title="{title}">{title}</strong></td>'
            f'<td class="num mono col-length"><div class="track-cell">{duration}</div></td></tr>').encode()


def test_probe_reads_fixture_playback_data_from_its_own_row():
    unrelated = row('Another song', entry={**ENTRY, 'localId': 'local-' + 'b' * 32})
    assert smoke.fixture_entry(unrelated + row()) == ENTRY
    assert smoke.fixture_entry(row(duration='—') + unrelated) is None
    assert smoke.fixture_entry(row(entry=None) + unrelated) is None
    assert smoke.fixture_entry(b'Fixture.wav \xc2\xb7 0:05' + unrelated) is None


@pytest.mark.parametrize('changed', [
    {'localId': 'not-a-source-id'},
    {'mediaUrl': '/local-audio/local-' + 'b' * 32},
    {'mediaUrl': 'https://example.com/local-audio/' + MEDIA_ID},
    {'source': 'youtube'},
])
def test_probe_rejects_invalid_playback_data(changed):
    with pytest.raises(AssertionError):
        smoke.fixture_entry(row(entry={**ENTRY, **changed}))


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires FFmpeg tools')
def test_probe_scans_read_only_wav_and_reopens_the_same_source(file_backed_store, tmp_path, monkeypatch, request):
    # Exercise the real scanner, rendered page, HTTP range route and persisted
    # catalog. System Linux decoders stand in for the native bundle here; the
    # native artifact smoke remains responsible for the actual macOS binaries.
    app_bundle = tmp_path / 'TuneConsole.app'
    tools = app_bundle / 'Contents/Frameworks/audio-tools'
    tools.mkdir(parents=True)
    for name in ('ffmpeg', 'ffprobe'):
        (tools / name).symlink_to(shutil.which(name))
    calculator = shutil.which('fpcalc')
    request.node.user_properties.append(('fingerprint_tool', calculator or 'controlled: host fpcalc unavailable'))
    if calculator:
        (tools / 'fpcalc').symlink_to(calculator)
    else:
        # Some development hosts omit Chromaprint. Still check that the smoke
        # passes the real decoded five seconds of PCM to the bundled-tool path.
        run = subprocess.run

        def fingerprint(command, **kwargs):
            if Path(command[0]) == tools / 'fpcalc':
                assert len(kwargs['input']) == 5 * 11025 * 2
                return subprocess.CompletedProcess(command, 0, stdout=b'AQAAA\n')
            return run(command, **kwargs)

        monkeypatch.setattr(subprocess, 'run', fingerprint)

    music = tmp_path / 'read-only music'

    def start(store):
        app = create_app(store, dict, background_work=False)
        return app, uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=0,
                                                log_config=None, log_level='error'))

    try:
        app, server = start(file_backed_store)
        with LiveServer(server):
            port = server.servers[0].sockets[0].getsockname()[1]
            media_id = smoke.check(port, app_bundle, music)
        assert stat.S_IMODE(music.stat().st_mode) == 0o555
        fixture = music / 'Fixture.wav'
        assert stat.S_IMODE(fixture.stat().st_mode) == 0o444
        before = fixture.stat()
        file_backed_store.conn.close()

        reopened = Store(tmp_path / 'store.db')
        try:
            reopened.init_schema()
            app, server = start(reopened)
            requests = []

            @app.middleware('http')
            async def record_request(request, call_next):
                requests.append((request.method, request.url.path))
                return await call_next(request)

            with LiveServer(server):
                port = server.servers[0].sockets[0].getsockname()[1]
                assert smoke.check(port, app_bundle, music, media_id=media_id) == media_id
                with pytest.raises(AssertionError, match='source ID changed'):
                    smoke.check(port, app_bundle, music, media_id='local-' + '0' * 32)
            assert not any(method == 'POST' for method, _ in requests)
            assert ('GET', f'/local-audio/{media_id}') in requests
            assert fixture.stat().st_mtime_ns == before.st_mtime_ns
        finally:
            reopened.conn.close()
    finally:
        if music.exists():
            music.chmod(0o755)


def test_macos_smoke_shell_syntax():
    subprocess.run(['bash', '-n', str(ROOT / 'packaging/macos/smoke.sh')], check=True)
