"""Separate capture, writer admission and publication on ordinary Local clicks."""
import cProfile
from collections import Counter
from datetime import datetime, timezone
from functools import wraps
import json
import pstats
import socket
from threading import local
from time import perf_counter, thread_time

import pytest
from playwright.sync_api import expect
import uvicorn

from tests.library_image.fixtures import managed_database, report_file
from tests.schema.check_local_page_query_actual import local_page_app  # noqa: F401
from tests.live_server import LiveServer
from yt_playlist.controllers.playback_feedback import PlaybackFeedback
from yt_playlist.core.playback_inbox_file import InboxFile, inbox_path, read
from yt_playlist.library import rating_actions
from yt_playlist.web.context import Ctx


def test_actual_saved_queue_composition():
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    rows = read(inbox_path(path))['captures']
    counts = Counter(row['kind'] for row in rows)
    evidence['total'] = len(rows)
    evidence['kinds'] = []
    for kind, count in counts.most_common():
        selected = [row for row in rows if row['kind'] == kind]
        times = [row['observed_at'] for row in selected]
        evidence['kinds'].append(dict(kind=kind, count=count,
            oldest=datetime.fromtimestamp(min(times), timezone.utc).isoformat(),
            newest=datetime.fromtimestamp(max(times), timezone.utc).isoformat(),
            frontend_applied=sum(bool(row.get('frontend_applied')) for row in selected),
            projected=sum(bool(row.get('projected')) for row in selected)))
    evidence['player_events'] = Counter(row['body'].get('kind') for row in rows if row['kind'] == 'player')
    evidence['first'] = [{key: row.get(key) for key in ('sequence', 'kind', 'observed_at')}
                         for row in rows[:5]]
    report_file('saved-queue-composition.json').write_text(json.dumps(evidence, indent=2))
    print(json.dumps({key: value for key, value in evidence.items()
                      if key in ('total', 'kinds', 'player_events', 'first')}, indent=2))


@pytest.mark.browser
def test_actual_local_rating_phase_analysis(local_page_app, page, monkeypatch):
    app, store, evidence = local_page_app
    calls = evidence['phase_calls'] = []
    active = local()

    def measure(owner, name, *, profile=False):
        original = getattr(owner, name)

        @wraps(original)
        def measured(*args, **kwargs):
            item = {'name': name, 'started': perf_counter(), 'journal_rows': 0}
            previous = getattr(active, 'call', None)
            active.call = item
            calls.append(item)
            if owner is Ctx:
                item['sequence_before'] = store.playback_feedback.queue.frontend_sequence
            if owner is PlaybackFeedback:
                item['row'] = {key: args[1].get(key) for key in ('sequence', 'kind', 'capture_id')}
            cpu = thread_time()
            profiler = cProfile.Profile() if profile else None
            try:
                result = (profiler.runcall(original, *args, **kwargs) if profiler
                          else original(*args, **kwargs))
                if owner in (Ctx, PlaybackFeedback):
                    item['result'] = ({'repeat_after': result.after}
                                      if hasattr(result, 'after') else result)
                return result
            finally:
                item.update(seconds=perf_counter() - item['started'],
                            cpu_seconds=thread_time() - cpu)
                if owner is Ctx:
                    item['sequence_after'] = store.playback_feedback.queue.frontend_sequence
                if profiler:
                    item['profile'] = [
                        {'file': key[0], 'function': key[2], 'calls': value[1],
                         'own_seconds': value[2], 'total_seconds': value[3]}
                        for key, value in sorted(pstats.Stats(profiler).stats.items(),
                                                key=lambda pair: pair[1][3], reverse=True)[:20]]
                active.call = previous

        monkeypatch.setattr(owner, name, measured)

    rows = InboxFile.rows

    def measured_rows(*args, **kwargs):
        for row in rows(*args, **kwargs):
            if (item := getattr(active, 'call', None)) is not None:
                item['journal_rows'] += 1
            yield row

    monkeypatch.setattr(InboxFile, 'rows', measured_rows)
    measure(rating_actions, 'save', profile=True)
    measure(rating_actions, 'project')
    measure(Ctx, '_apply_frontend')
    measure(PlaybackFeedback, '_publish_observation')
    measure(InboxFile, 'append')
    try:
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            base = f'http://127.0.0.1:{listener.getsockname()[1]}'
            server = uvicorn.Server(uvicorn.Config(app, log_level='warning',
                                                  timeout_graceful_shutdown=5))
            with LiveServer(server, sockets=[listener]):
                try:
                    page.set_viewport_size({'width': 1440, 'height': 900})
                    assert page.goto(base + '/privacy').ok
                    page.locator('#local-library-link').click()
                    expect(page.locator('.local-track-table tbody tr')).to_have_count(100)
                    page.wait_for_function('!navigation.transition')
                    heart = page.locator('.local-track-table .like-btn').first
                    desired = 'INDIFFERENT' if heart.get_attribute('aria-pressed') == 'true' else 'LIKE'
                    started = perf_counter()
                    with page.expect_response(lambda response: response.request.method == 'POST'
                                              and response.url.endswith('/rating')) as reply:
                        heart.click()
                    response = reply.value
                    result = response.json()
                    evidence['click'] = dict(seconds=perf_counter() - started, result=result)
                    assert response.ok and result['ok'] and result['status'] == desired
                    with store.read_view() as reader:
                        assert reader.tracks.recording_rating_status(result['recording_id']) == desired
                finally:
                    page.screenshot(path=report_file('local-rating-priority.png'))
    finally:
        report_file('local-rating-phase-analysis.json').write_text(json.dumps(evidence, indent=2))
        print(json.dumps({'click': evidence.get('click'),
            'phase_counts': Counter(call['name'] for call in calls), 'phases': [
            {key: value for key, value in call.items() if key != 'profile'}
            for call in calls if call['name'] in ('save', 'project', 'append')],
            'frontend_tail': [call for call in calls if call['name'] == '_apply_frontend'][-5:]},
            indent=2))
