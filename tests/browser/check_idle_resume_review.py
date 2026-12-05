"""Retain full diagnostics for the current-relay silent-song resume workflow."""
import json
from pathlib import Path

import pytest

from tests.browser.test_extension_lifecycle_browser import installed_bridge  # noqa: F401
from tests.browser.test_now_playing_resume_browser import (
    test_now_playing_resumes_idle_radio_episode as _exercise_idle_resume,
)


@pytest.mark.browser
@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize('single_app', [False, True], ids=['as-handed-off', 'single-app'])
def test_silent_current_resume_records_observed_state(installed_bridge, single_app):
    h = installed_bridge
    report = Path('/tmp/tuneconsole-root-review-1960-idle-diagnostics-20261204') / str(single_app)
    report.mkdir(parents=True, exist_ok=True)
    original_eventually = h.eventually
    origin = h.worker.evaluate('TC_CONFIG.appOrigin')
    closed = []

    def observed_eventually(predicate, message='extension condition timed out', timeout=8):
        if single_app:
            # The extension may auto-open a second app document. Isolate the
            # handed-off single-document journey without changing playback.
            for page in h.context.pages:
                if page.url == origin + '/':
                    closed.append(page.url)
                    page.close()
        try:
            return original_eventually(predicate, message, timeout)
        except AssertionError:
            evidence = {'radio': h.app.state.ctx.radio.status(),
                        'bridge': h.bridge.now_playing, 'pages': []}
            for index, page in enumerate(h.context.pages):
                if page.is_closed():
                    continue
                state = page.evaluate('''async () => ({
                    url: location.href,
                    locks: await navigator.locks?.query(),
                    command: window.resumeResult,
                    browser: window.playbackController?.state(),
                    snapshot: window.playbackStatus?.snapshot,
                    media: Array.from(document.querySelectorAll('audio,video'), media => ({
                        src: media.currentSrc, paused: media.paused, ended: media.ended,
                        currentTime: media.currentTime, readyState: media.readyState,
                        muted: media.muted, volume: media.volume})),
                })''')
                evidence['pages'].append(state)
                page.screenshot(path=str(report / f'page-{index}.png'), full_page=True)
            (report / 'observed-state.json').write_text(json.dumps(evidence, indent=2) + '\n')
            raise

    h.eventually = observed_eventually
    h.context.tracing.start(screenshots=True, snapshots=True, sources=True)
    try:
        _exercise_idle_resume(h, failed_resume=True)
    finally:
        h.eventually = original_eventually
        (report / 'isolation.json').write_text(json.dumps({'closed_app_tabs': closed}) + '\n')
        h.context.tracing.stop(path=str(report / 'trace.zip'))
