"""Bounded, same-origin browser evidence without collecting audio or annotations."""
import logging
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from yt_playlist.web.app import create_app


@pytest.mark.parametrize('enabled', ['0', '1'])
def test_audio_browser_diagnostics_log_capabilities_and_card_state(store, monkeypatch, caplog, enabled):
    monkeypatch.setenv('YT_PLAYLIST_AUDIO_VIBES', enabled)
    value = {'page_id': 'diagnostic-document', 'asset_version': 'checked-asset',
        'event': 'cards', 'path': '/playlists', 'run_id': str(uuid4()),
        'card_count': 1, 'card_visible': True, 'can_label': True, 'samples': 0,
        'runtime_available': True, 'locks_available': True, 'secure_context': True}
    with TestClient(create_app(store, lambda: {}), base_url='http://127.0.0.1') as client:
        with caplog.at_level(logging.INFO, logger='yt_playlist.web.routes.audio_vibes'):
            changes = store.conn.total_changes
            response = client.post('/audio-vibes/diagnostics', json=value)
            assert store.conn.total_changes == changes
        assert response.status_code == 200
        assert response.json() == {'recorded': True}
    records = [record for record in caplog.records if record.message.startswith('Audio vibe browser:')]
    assert len(records) == 1
    assert all(repr(item) in records[0].message for item in value.values())


def test_audio_browser_diagnostics_reject_unbounded_and_cross_origin_input(store, caplog):
    value = {'page_id': 'document', 'asset_version': 'asset', 'event': 'started', 'path': '/'}
    with TestClient(create_app(store, lambda: {}), base_url='http://127.0.0.1') as client:
        for patch in ({'event': 'arbitrary-event'}, {'detail': 'x' * 257}, {'samples': 4},
                      {'run_id': 'invalid'}, {'card_visible': 'true'}, {'audio': [1, 2]}):
            assert client.post('/audio-vibes/diagnostics', json=value | patch).status_code == 422
        assert client.post('/audio-vibes/diagnostics', content=' ' * 65537).status_code == 413
        for origin in ('https://other.example', 'chrome-extension://opmmbolbdgdkphfocffpjpgmelkkjkcn'):
            assert client.post('/audio-vibes/diagnostics', json=value,
                               headers={'Origin': origin}).status_code == 403
    assert not any(record.message.startswith('Audio vibe browser:') for record in caplog.records)


def test_audio_vibes_parse_handles_client_disconnect_without_error_traceback(caplog):
    import asyncio
    from fastapi import HTTPException
    from starlette.requests import ClientDisconnect
    from yt_playlist.web.routes.audio_vibes import BrowserDiagnostic, parse

    class DisconnectingRequest:
        async def stream(self):
            yield b'{"page_id":'
            raise ClientDisconnect()

    with caplog.at_level(logging.ERROR):
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(parse(DisconnectingRequest(), BrowserDiagnostic))
    assert exc_info.value.status_code == 499
    assert not caplog.records


def test_2638_extension_owned_playback_diagnostic_ignores_paused_video_flapping():
    from pathlib import Path
    import shutil
    import subprocess

    node = shutil.which('node')
    assert node is not None
    src = Path('src/yt_playlist/web/static/audio-vibe-collection.js').read_text(encoding='utf-8')
    fn_start = src.index('function playbackHint() {')
    fn_end = src.index('\nfunction ', fn_start + 1)
    fn_src = src[fn_start:fn_end]
    script = f"""
const assert = require('node:assert/strict');
const posted = [];
const diagnostics = new Map();
let port = {{}};
let status = {{phase: 'ready'}};
let closed = false;
let run = null;
let receivedAt = 1000;
const window = {{playbackStatus: {{snapshot: null}}, tvPlaybackControls: null}};
function diagnose(event, detail = {{}}, signature = JSON.stringify(detail), slot = event) {{
  if (closed || diagnostics.get(slot) === signature) return;
  diagnostics.set(slot, signature);
  posted.push({{event, detail}});
}}
{fn_src}
window.playbackStatus.snapshot = {{connected: true, now_playing: {{video_id: 'v1', paused: true, snapshot_age: 0.1}}}};
playbackHint();
window.playbackStatus.snapshot = {{connected: true, now_playing: null}};
playbackHint();
window.playbackStatus.snapshot = {{connected: true, now_playing: {{video_id: 'v1', paused: true, snapshot_age: 0.1}}}};
playbackHint();
assert.equal(posted.length, 1);
assert.equal(posted[0].detail.reason, 'extension_owned');
"""
    res = subprocess.run([node, '-e', script], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stdout + res.stderr
