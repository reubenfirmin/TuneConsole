"""Identity validation and ordered autosave through the rendered Setup form."""
import socket
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.live_server import LiveServer
from tests.web.test_history_import_jobs import REPORT
from tests.web.test_setup_identities import CheckedClient
from yt_playlist.composition.runtime import Runtime
from yt_playlist.library import takeout
from yt_playlist.composition.spotify_transfer_composition import reports
from yt_playlist.web.app import create_app

pytestmark = pytest.mark.browser


def test_setup_home_tiles_load_images_without_404s(live_identity_setup, page, request):
    failed_static = []
    page.on('response', lambda resp: failed_static.append((resp.status, resp.url))
            if '/static/' in resp.url and resp.status >= 400 else None)
    page.set_viewport_size({'width': 1440, 'height': 950})
    page.goto(f'{live_identity_setup.base}/setup', wait_until='networkidle')
    expect(page.get_by_role('tab', name='Home', exact=True)).to_have_attribute('aria-selected', 'true')
    imgs = page.locator('.setup-home-tile img')
    expect(imgs).to_have_count(3)
    states = imgs.evaluate_all(
        '(els) => els.map(el => ({src: el.getAttribute("src"), complete: el.complete, '
        'naturalWidth: el.naturalWidth, naturalHeight: el.naturalHeight}))')
    assert [s['src'] for s in states] == [
        '/static/onboarding-mixes.webp',
        '/static/onboarding-albums.webp',
        '/static/onboarding-radio.webp',
    ]
    assert all(s['complete'] and s['naturalWidth'] > 0 and s['naturalHeight'] > 0 for s in states)
    assert failed_static == []
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'setup-home-tiles.png'))


def test_itunes_provider_card_keeps_its_icon_after_setup_refresh(live_app, page, request):
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/setup?tab=enrichment')
    page.reload()
    card = page.locator('#setup-itunes')
    expect(card).to_be_visible()
    expect(card).to_contain_text('US iTunes storefront')
    assert card.locator('.provider-icon svg circle').count() == 1
    assert card.locator('.provider-icon svg ellipse').count() == 2
    lastfm_key_link = page.locator('#setup-lastfm .provider-key-heading a')
    expect(lastfm_key_link).to_have_text('Get a key')
    expect(lastfm_key_link).to_have_attribute('href', 'https://www.last.fm/api/account/create')
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'itunes-provider-setup.png'), full_page=True)


def test_discogs_token_can_be_saved_from_setup(live_app, page, request):
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/setup?tab=enrichment')
    lastfm = page.locator('#setup-lastfm')
    lastfm.get_by_label('Connect Last.fm').fill('browser-test-lastfm-key')
    lastfm.get_by_role('button', name='Save key').click()
    expect(lastfm.get_by_text('API key saved')).to_be_visible()
    card = page.locator('#setup-discogs')
    expect(card).to_be_visible()
    expect(card.locator('.provider-key-heading a')).to_have_attribute(
        'href', 'https://www.discogs.com/settings/developers')
    card.get_by_label('Connect Discogs').fill('browser-test-token')
    card.get_by_role('button', name='Save token').click()
    expect(card.get_by_text('API key saved')).to_be_visible()
    page.reload()
    expect(lastfm.get_by_text('API key saved')).to_be_visible()
    expect(card.get_by_text('API key saved')).to_be_visible()
    expect(lastfm.get_by_role('button', name='Replace')).to_be_visible()
    expect(card.get_by_role('button', name='Replace')).to_be_visible()
    assert 'browser-test-token' not in page.content()
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'discogs-provider-setup.png'))
    card.get_by_role('button', name='Replace').click()
    expect(card.get_by_label('Connect Discogs')).to_be_visible()


@contextmanager
def _live_server(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="warning",
        ))
        with LiveServer(server, sockets=[sock], startup_timeout=5):
            yield f"http://127.0.0.1:{port}"


@pytest.fixture
def live_identity_setup(store, tmp_path, monkeypatch):
    store.settings.set_setting("last_sync_at", "1.0")
    runtime = Runtime(store, tmp_path / "config.toml")
    clients = {"main": CheckedClient("Main account"), "Brand": CheckedClient("My brand", handle="@mybrand")}
    monkeypatch.setattr("yt_playlist.composition.runtime.build_client", lambda cfg, bridge: clients[cfg.label])
    runtime.apply_setup([{"label": "main", "credential_ref": "browser.json", "is_master": True}])
    app = create_app(store, runtime.clients, now_fn=lambda: 1.0, setup=runtime)
    with _live_server(app) as base:
        yield SimpleNamespace(base=base, clients=clients, store=store, ctx=app.state.ctx)


def _add_identity(page, base):
    page.goto(f"{base}/setup?tab=identities")
    page.get_by_role("button", name="+ Add identity", exact=True).click()
    page.get_by_label("Label for identity 2", exact=True).fill("Brand")
    page.get_by_label("Brand account ID for identity 2", exact=True).fill("123456789012345678901")
    page.get_by_label("Brand account ID for identity 2", exact=True).blur()
    expect(page.locator('form[x-ref="form"]')).to_have_attribute("aria-busy", "false")
    page.get_by_role("button", name="Close Brand account ID help", exact=True).click()


def test_setup_import_renders_one_source_and_keeps_progress_after_navigation(
        live_identity_setup, page, monkeypatch, request):
    started, finish = threading.Event(), threading.Event()

    def held_import(store, raw, *, on_progress):
        on_progress('Matching 39,689 history entries to your library…')
        started.set()
        assert finish.wait(20)
        return {**REPORT, 'matched': 1,
                'import_id': store.history.record_takeout_import('held', 1, 1000, [], 0)}

    monkeypatch.setattr(takeout, 'import_takeout', held_import)
    base = live_identity_setup.base
    page.set_viewport_size({'width': 1440, 'height': 950})
    page.goto(f'{base}/setup')
    expect(page.get_by_role('tab', name='Home', exact=True)).to_have_attribute('aria-selected', 'true')
    page.get_by_role('tab', name='Import', exact=True).click()
    expect(page.get_by_role('heading', name='Imports', exact=True)).to_be_visible()
    picker = page.get_by_label('Import from')
    expect(picker).to_have_value('')
    takeout_panel = page.locator('#setup-takeout')
    expect(takeout_panel).to_be_hidden()
    picker.select_option('takeout')
    expect(takeout_panel).to_be_visible()
    expect(page.locator('#spotify-library-import-block')).to_be_hidden()
    expect(page.locator('#spotify-import-block')).to_be_hidden()

    import_requests = []
    page.route('**/import/takeout', lambda route: import_requests.append(route))
    takeout_panel.locator('input[type=file]').set_input_files({
        'name': 'watch-history.json', 'mimeType': 'application/json', 'buffer': b'[]',
    })
    takeout_panel.get_by_role('button', name='Import history', exact=True).click()
    expect(takeout_panel.get_by_text('Stay here until processing starts.', exact=False)).to_be_visible()
    assert len(import_requests) == 1
    try:
        import_requests[0].continue_()
        expect(page.get_by_text('You can leave this page now.', exact=False)).to_be_visible()
        assert started.is_set()
        page.goto(f'{base}/setup?tab=import')
        progress = page.locator('#setup-history-takeout')
        expect(progress).to_contain_text('Matching 39,689 history entries')
        page.get_by_label('Import from').select_option('takeout')
        page.screenshot(path=str(Path(request.config.getoption('output')) / 'setup-import-progress.png'))
        finish.set()
        expect(progress).to_contain_text('Import complete.')
        expect(page.locator('#setup-import-summary').get_by_role('columnheader', name='Last import')).to_be_visible()
    finally:
        finish.set()


@pytest.mark.parametrize('source,button', [
    ('spotify-library', 'Choose playlists and destination'),
    ('spotify', 'Import Spotify history'),
    ('takeout', 'Import history'),
])
def test_setup_import_file_picker_has_choose_selected_and_clear_states(
        live_identity_setup, page, request, source, button):
    page.set_viewport_size({'width': 1440, 'height': 950})
    page.goto(f'{live_identity_setup.base}/setup?tab=import&source={source}')
    form = page.locator({
        'spotify-library': '#spotify-library-import-block form',
        'spotify': '#spotify-import-block form',
        'takeout': '#takeout-import-block form',
    }[source]).first
    choose = form.get_by_role('button', name='Choose file')
    submit = form.get_by_role('button', name=button)
    expect(choose).to_be_visible()
    expect(submit).to_be_hidden()
    with page.expect_file_chooser() as picker:
        choose.focus()
        choose.press('Enter')
    picker.value.set_files({'name': 'history.zip', 'mimeType': 'application/zip', 'buffer': b'example'})
    expect(choose).to_be_hidden()
    expect(form.get_by_text('history.zip', exact=True)).to_be_visible()
    expect(submit).to_be_enabled()
    page.screenshot(path=str(Path(request.config.getoption('output')) / f'setup-import-{source}-selected.png'))
    clear = form.get_by_role('button', name='Clear selected file')
    clear.focus()
    clear.press('Enter')
    expect(form.get_by_text('history.zip', exact=True)).to_be_hidden()
    expect(choose).to_be_visible()
    expect(submit).to_be_hidden()
    assert form.locator('input[type=file]').evaluate('(input) => input.files.length') == 0


@pytest.mark.parametrize('width', [1440])
def test_setup_import_summary_shows_comparable_history_counts(live_identity_setup, page, request, width):
    t = live_identity_setup
    iid = t.store.accounts.get_accounts()[0].id
    shared = ('shared', None, 1700000000)
    t.store.history.import_listening_events(iid, [shared], source='spotify_export')
    t.store.history.import_listening_events(iid, [shared], source='takeout')
    t.store.settings.set_setting('spotify_imported_at', '1700000000')
    t.store.settings.set_setting('takeout_imported_at', '1700000000')
    t.store.discovery.seed_spotify_artists(iid, {'Shared Artist': 3}, 1, import_key='setup-history')
    t.store.discovery.upsert_discovered_artist('Model Only', 1, [], [], None, 1, source='spotify_model')
    import_id = t.store.history.record_takeout_import('setup-history', iid, 1, [], 0)
    t.store.discovery.seed_takeout_artists(import_id, {'Shared Artist': 3}, 1, min_plays=3)
    page.set_viewport_size({'width': width, 'height': 950})
    page.goto(f'{t.base}/setup?tab=import')
    summary = page.locator('#setup-import-summary')
    table = summary.get_by_role('table', name='Imports')
    expect(table.get_by_role('columnheader')).to_have_text([
        'Source', 'Listening history', 'Artists from history', 'Last import', 'Status'])
    expect(table.locator('tbody tr')).to_have_count(3)
    for source in ('Spotify listening history', 'YouTube listening history'):
        expect(table.get_by_role('row').filter(has_text=source).locator('td').first).to_have_text('1')
        expect(table.get_by_role('row').filter(has_text=source).locator('td').nth(1)).to_have_text('1')
    expect(summary).not_to_contain_text('matched play')
    expect(summary.get_by_text('2023-11-14', exact=True)).to_have_count(2)
    columns = table.locator('tbody tr').first.locator('th, td').evaluate_all(
        '(cells) => cells.map(cell => cell.getBoundingClientRect().left)')
    for row in table.locator('tbody tr').all():
        assert row.locator('th, td').evaluate_all(
            '(cells) => cells.map(cell => cell.getBoundingClientRect().left)') == columns
    assert table.evaluate('(table) => table.getBoundingClientRect().right <= table.parentElement.getBoundingClientRect().right')
    page.get_by_label('Import from').select_option('spotify')
    form = page.locator('#spotify-import-block')
    expect(form).not_to_contain_text('Spotify history contributes')
    expect(form).not_to_contain_text('track-days')
    page.screenshot(path=str(Path(request.config.getoption('output')) / f'setup-previous-imports-{width}.png'))


def test_spotify_transfer_status_keeps_previous_import_date(live_identity_setup, page, request):
    t = live_identity_setup
    completed = datetime(2026, 11, 7, 12)
    t.store.settings.set_setting('spotify_library_imported_at', str(completed.timestamp()))
    account = t.store.accounts.get_accounts()[0]
    transfer = reports(t.ctx)
    summary = page.locator('#setup-import-summary')
    transfer.running = True
    transfer.message = 'Matching tracks · 32 of 82'
    history, created = t.ctx.jobs.create_or_rejoin('history_import', {'source': 'spotify'})
    assert created
    try:
        transfer.save({
            'account_id': account.id, 'status': 'running', 'phase': 'import', 'playlists_found': 3,
            'track_entries': 82, 'albums_found': 2, 'estimate_label': 'about 5 minutes',
        })
        page.goto(f'{t.base}/setup?tab=import')
        expect(summary.get_by_text('2026-11-07', exact=True)).to_be_visible()
        expect(page.get_by_label('Import from')).to_have_value('')
        active = summary.locator('[data-spotify-active]')
        expect(active).to_have_text(['Matching tracks · 32 of 82', 'Queued'])
        history.events.append({'text': 'Reading history'})
        transfer.message = 'Saving albums · 1 of 2'
        expect(active).to_have_text(['Saving albums · 1 of 2', 'Reading history'])
        for path, image in [('spotify', 'spotify-history.svg'), ('spotify-library', 'spotify-import.webp')]:
            notice = page.request.get(f'{t.base}/import/{path}/notice').text()
            assert image in notice and 'href="/setup?tab=import">View status' in notice
        page.screenshot(path=str(Path(request.config.getoption('output')) /
                                 'setup-spotify-prior-and-running.png'))
    finally:
        history.done = True
        transfer.message = None
        transfer.running = False

    for job, role, action in (
        ({'status': 'done', 'report': {}}, 'link', 'View latest Spotify import report'),
        ({'status': 'error', 'error': 'Transfer stopped'}, 'button', 'Retry transfer'),
    ):
        transfer.save({'account_id': account.id, **job})
        page.reload()
        expect(summary.get_by_text('2026-11-07', exact=True)).to_be_visible()
        expect(summary.get_by_role(role, name=action)).to_be_visible()
        if job['status'] == 'done':
            expect(summary.get_by_role(role, name=action)).to_have_attribute(
                'href', '/import/spotify-library/report')
        page.screenshot(path=str(Path(request.config.getoption('output')) /
                                 f'setup-spotify-prior-and-{job["status"]}.png'), full_page=True)


def test_add_identity_stays_on_identities_and_shows_live_validation(live_identity_setup, page):
    t = live_identity_setup
    _add_identity(page, t.base)
    expect(page).to_have_url(f"{t.base}/setup?tab=identities")
    expect(page.get_by_role("tab", name="Identities", exact=True)).to_have_attribute("aria-selected", "true")
    expect(page.locator('[role="status"][x-show="identityMessage"]')).to_be_hidden()
    expect(page.get_by_label("Label for identity 2", exact=True)).to_have_value("Brand")
    expect(page.locator(".identity-auth--valid")).to_have_count(2)
    expect(page.get_by_role("button", name="Brand: authenticated", exact=True)).to_be_visible()
    expect(page.get_by_role("region", name="Account connection checks")).to_have_count(0)
    expect(page.get_by_text("My brand", exact=False)).to_have_count(0)
    expect(page.get_by_role("button", name="Save and check", exact=True)).to_be_hidden()
    expect(page.get_by_text("You’re authenticated again", exact=False)).to_have_count(0)
    page.reload()
    expect(page.get_by_role("tab", name="Identities", exact=True)).to_have_attribute("aria-selected", "true")


@pytest.mark.parametrize("first_fails", [True])
def test_changes_during_an_autosave_are_saved_in_order(live_identity_setup, page, first_fails):
    t = live_identity_setup
    _add_identity(page, t.base)
    expect(page.locator(".identity-auth--valid")).to_have_count(2)
    original = next(i for i in t.store.accounts.get_accounts() if i.label == "Brand")
    t.clients["First label"] = t.clients["Second label"] = t.clients["Brand"]
    held = []

    def hold_first(route):
        if not held:
            held.append(route)
        else:
            route.continue_()

    page.route("**/setup?tab=identities", hold_first)
    label = page.get_by_label("Label for identity 2", exact=True)
    label.fill("First label")
    label.blur()
    expect(page.locator('form[x-ref="form"]')).to_have_attribute("aria-busy", "true")
    assert len(held) == 1
    label.fill("Second label")
    label.blur()
    held[0].fulfill(status=503, content_type="application/json", body='{"error":"Temporary failure"}')
    expect(page.locator('form[x-ref="form"]')).to_have_attribute("aria-busy", "false")
    saved = next(i for i in t.store.accounts.get_accounts() if i.label == "Second label")
    assert (saved.id, saved.brand_account_id) == (original.id, original.brand_account_id)
    expect(label).to_have_value("Second label")
    expect(page.locator(".identity-auth--valid")).to_have_count(2)
    expect(page.get_by_role("alert")).to_have_count(0)
