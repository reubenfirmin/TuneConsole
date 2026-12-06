"""Explicit read-only observation of the installed session; never controls audio."""
from datetime import datetime, timezone
import json
from pathlib import Path
import time

import pytest


@pytest.mark.browser
def test_observe_installed_playback_without_controls(playwright, record_property):
    report = {'observed_utc': datetime.now(timezone.utc).isoformat(),
              'actions': 'GET /bridge/status and GET /radio/playlist only; no page JavaScript, extension commands, playback controls or /radio/status preparation',
              'requests': []}
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')
    output = Path(f'/tmp/tuneconsole-root-review-installed-playback-observation-{stamp}.json')
    context = playwright.request.new_context(timeout=30000)
    try:
        for route in ('/bridge/status', '/radio/playlist', '/bridge/status'):
            started = time.monotonic()
            response = context.get('http://127.0.0.1:8765' + route)
            row = {'route': route, 'status': response.status,
                   'seconds': time.monotonic() - started,
                   'observed_utc': datetime.now(timezone.utc).isoformat(),
                   'content': response.json() if route == '/bridge/status' else response.text()}
            report['requests'].append(row)
            output.write_text(json.dumps(report, indent=2) + '\n')
            assert response.status == 200
        record_property('report', str(output))
        record_property('actions', report['actions'])
        record_property('playing_before', report['requests'][0]['content'])
        record_property('playing_after', report['requests'][-1]['content'])
    finally:
        context.dispose()
