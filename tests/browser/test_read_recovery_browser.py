"""Expired SQLite reads keep a usable document and retry without user action."""
from contextvars import ContextVar
import json
from pathlib import Path
from yt_playlist.core import sqlite as sqlite3
import time
from types import SimpleNamespace

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.browser_fixtures import _free_port
from tests.live_server import LiveServer
from yt_playlist.core.activity import WorkBudgetExceeded, work_budget
from yt_playlist.core.lock_diagnostics import database_operation
from yt_playlist.web.app import create_app
from yt_playlist.composition import updatecheck


@pytest.fixture
def recovery_app(file_backed_store, monkeypatch):
    store = file_backed_store
    account = store.accounts.upsert_account('main', None, True)
    entry = store.tracks.upsert_track('v', 'Song', 'Artist', None, 100)
    playlist = store.playlists.upsert_playlist(account, 'PL', 'My music', 1, 'h', 1)
    store.playlists.set_playlist_tracks(playlist, [entry])
    store.settings.set_setting('last_sync_at', '1')
    store.settings.set_setting('onboard_dismissed', '1')
    state = SimpleNamespace(remaining=2, attempts=[], expired_reads=[], mutations=0, confirmed_mutations=0)
    original = store.collection.collection_artists
    timed_read = ContextVar('timed_read', default=None)
    active_events = []
    acquire, release = store._acquire_reader, store._release_reader

    def acquire_reader(*args, **kwargs):
        reader = acquire(*args, **kwargs)
        events = timed_read.get()
        if events is not None:
            events.append('acquired')
            active_events.append(events)
        return reader

    def release_reader(*args, **kwargs):
        release(*args, **kwargs)
        events = timed_read.get()
        if events is None and active_events:
            events = active_events.pop(0)
        elif events in active_events:
            active_events.remove(events)
        if events is not None:
            events.append('released')

    monkeypatch.setattr(store, '_acquire_reader', acquire_reader)
    monkeypatch.setattr(store, '_release_reader', release_reader)

    def artists(*, playable_only=True):
        state.attempts.append(time.monotonic())
        if state.remaining:
            state.remaining -= 1
            events = []
            token = timed_read.set(events)
            try:
                with store.read_view() as reader:
                    state.expired_reads.append((reader.conn, events))
                    with work_budget(.005):
                        reader.conn.execute('WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL '
                            'SELECT x+1 FROM n WHERE x<100000000) SELECT SUM(x) FROM n').fetchone()
            finally:
                timed_read.reset(token)
        return original(playable_only=playable_only)

    monkeypatch.setattr(store.collection, 'collection_artists', artists)
    # Recovery pages must keep the same heartbeat that prevents a packaged
    # backend from deciding its UI has closed after a plain error document.
    monkeypatch.setenv('YT_PLAYLIST_EXIT_ON_IDLE', '1')
    monkeypatch.setattr(updatecheck, 'is_dev_install', lambda: True)
    app = create_app(store, lambda: {}, now_fn=lambda: 1, background_work=False)

    @app.get('/test-fragment')
    def fragment(q: str):
        artists()
        from fastapi.responses import HTMLResponse
        return HTMLResponse(f'<p>Loaded {q}</p>')

    @app.post('/test-mutation')
    def mutation():
        state.mutations += 1
        raise WorkBudgetExceeded('Mutation expired')

    @app.get('/test-json-read')
    def json_read():
        artists()
        return {'loaded': True}

    @app.post('/test-confirmed-mutation')
    def confirmed_mutation():
        state.confirmed_mutations += 1
        return {'saved': state.confirmed_mutations}

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
    with LiveServer(server):
        yield f'http://127.0.0.1:{port}', state, store


def test_initial_document_recovers_from_repeated_sql_timeouts(page, recovery_app, monkeypatch):
    from tests.browser.test_audio_vibes_browser import CARDS, DESCRIPTIONS, seed_samples, visible_card

    monkeypatch.setenv('YT_PLAYLIST_AUDIO_VIBES', '1')
    url, state, store = recovery_app
    value, = seed_samples(store, count=1)
    record = {'id': value['run_id'], 'dismissed': False, 'draft': None, 'dirty': False,
              'sample_ids': [], 'playback': {key: value[key] for key in ('video_id', 'title', 'artist')}}
    page.add_init_script('localStorage.setItem(' + json.dumps(CARDS) + ', '
                         + json.dumps(json.dumps([record])) + ');')
    delivery = {'offline': True}
    page.route('**/audio-vibes/feedback', lambda route: route.fulfill(
        status=503, json={'detail': 'Controlled label delivery outage'})
        if delivery['offline'] else route.continue_())
    errors, heartbeats = [], []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('request', lambda request: heartbeats.append(request.url)
            if '/heartbeat?' in request.url else None)
    page.set_viewport_size({'width': 1440, 'height': 900})
    assert page.goto(url + '/artists').status == 503
    page.evaluate('window.recoveryDocument=document;window.vibeRoot=document.querySelector("[data-audio-vibe-banner]")')
    expect(page.locator('[data-audio-vibe-collection]')).to_have_count(1)
    expect(page.locator('[data-audio-vibe-banner]')).to_have_count(1)
    expect(page.get_by_role('heading', name='Loading your library…')).to_be_visible()
    expect(page.locator('.topbar').get_by_role('link', name='Playlists', exact=True)).to_be_visible()
    expect(page.locator('main h1')).to_have_text('Artists', timeout=15000)
    expect(page.locator('main').get_by_role('link', name='Artist', exact=True)).to_be_visible()
    assert page.evaluate('document===window.recoveryDocument && window.vibeRoot===document.querySelector("[data-audio-vibe-banner]")')
    card = visible_card(page)
    expect(card.locator('[data-vibe-track]')).to_have_text(value['title'])
    card.get_by_role('button', name=DESCRIPTIONS['concentrate'], exact=True).click()
    page.wait_for_function('JSON.parse(localStorage.getItem(' + json.dumps(CARDS) + '))[0].dirty')
    page.evaluate('window.retainedVibeCard=document.querySelector("[data-vibe-card]")')
    # Enter and leave the model map through intercepted links after recovery.
    page.locator('.topbar').get_by_role('button', name='Tools', exact=True).click()
    page.locator('.topbar').get_by_role('link', name='Audit', exact=True).click()
    expect(page.locator('.page-model-admin')).to_be_visible()
    expect(page.locator('[data-audio-vibe-banner]')).to_be_hidden()
    page.locator('.topbar').get_by_role('link', name='Playlists', exact=True).click()
    expect(page.locator('main h1')).to_have_text('Playlists')
    assert page.evaluate('document===window.recoveryDocument && window.vibeRoot===document.querySelector("[data-audio-vibe-banner]")')
    assert page.evaluate('window.retainedVibeCard===document.querySelector("[data-vibe-card]")')
    expect(card.get_by_role('button', name=DESCRIPTIONS['concentrate'], exact=True)).to_have_attribute('aria-pressed', 'true')
    delivery['offline'] = False
    expect(card.locator('[data-vibe-feedback-status]')).to_have_text('Saved', timeout=15000)
    answer = store.audio_vibes.feedback(value['run_id'])
    assert answer['vibes'] == ['concentrate'] and answer['sample_ids'] == [value['id']]
    expect(page.locator('#navigation-error')).to_have_count(0)
    assert len(state.attempts) == 3
    assert state.attempts[2] - state.attempts[1] >= 1.8
    assert heartbeats and not errors
    # A successful reader may be active while the two expired reads have each
    # released their own permit and connection. Writes can still proceed.
    with database_operation('subsequent successful read'), store.read_view() as reader:
        assert reader.conn.execute('SELECT 1').fetchone()[0] == 1
        assert len(state.expired_reads) == 2
        for connection, events in state.expired_reads:
            assert events == ['acquired', 'released']
            with pytest.raises(sqlite3.ProgrammingError, match='closed'):
                connection.execute('SELECT 1')
        store.settings.set_setting('after_timeout', 'saved')
    assert store.settings.get_setting('after_timeout') == 'saved'






def test_htmx_keeps_content_and_query_parameters_until_read_recovers(page, recovery_app):
    url, state, _ = recovery_app
    state.remaining = 1
    page.goto(url + '/playlists')
    page.evaluate('''() => {
        const region = document.createElement('section');
        region.innerHTML = `<button hx-get="/test-fragment" hx-target="#recover-fragment"
            hx-vals='{"q":"my music"}'>Load detail</button>
            <div id="recover-fragment"><p>Existing detail</p></div>`;
        document.querySelector('main').append(region); htmx.process(region);
    }''')
    page.get_by_role('button', name='Load detail', exact=True).click()
    target = page.locator('#recover-fragment')
    expect(target).to_have_attribute('aria-busy', 'true')
    expect(target).to_have_text('Existing detail')
    expect(target).to_have_text('Loaded my music', timeout=10000)
    assert len(state.attempts) == 2
    assert state.attempts[1] - state.attempts[0] >= 1.8
    expect(target).not_to_have_attribute('aria-busy', 'true')
