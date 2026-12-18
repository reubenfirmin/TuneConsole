import re
from copy import deepcopy
import logging
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs

import pytest
from playwright.sync_api import expect

from tests.home_fixture_support import browser_store as store, publish_menu, returning_listener
from tests.test_mode_cards_route import prepare_home
from tests.visual_support import capture
from yt_playlist.rec import account_growth, home_cards, home_prepared, home_vibe, mix_tuning
from yt_playlist.util.matching import identity_key


def prepare(store):
    """Finish a private measured-sound input with this app's listening history."""
    # These controls operate after the listener has earned Vibes access.
    returning_listener(store, 'vibes', now=1)
    store.settings.set_setting("last_sync_at", "1")
    store.settings.set_setting("onboard_dismissed", "1")
    iid = store.accounts.get_accounts()[0].id
    for i, genre in enumerate(["Jazz", "Techno", "Trance", "Indie Rock", "Ambient", "Classical"]):
        tid = store.tracks.upsert_track(f"favorite-{i}", f"Favorite {i}", f"Favorite artist {i}", None, None)
        store.tracks.set_track_genre(tid, genre)
        store.tracks.set_track_year(tid, 1960 + i * 10)
        for day in range(10):
            store.history.record_history_plays(iid, 1 - day * 86400,
                [identity_key(f"Favorite {i}", f"Favorite artist {i}")], source_timezone="UTC")
    prepare_home(store, 1)
    assert store.recommendations.candidate_page('fresh', 'all', 'fresh', limit=1)['tracks']


@pytest.fixture(autouse=True)
def finish_vibe_routes(page):
    yield
    # A root-page route.fetch can still be completing after the last assertion.
    # Drain original handlers before context teardown or the next case inherits
    # their TargetClosedError. Waiting also preserves failures in those handlers.
    page.unroute_all(behavior='wait')


@pytest.fixture
def prepared_vibe_app(request, measured_browser_home_store, home_pages_only):
    # Restore before live_app creates its account, playlist and application
    # settings. A later SQL restore would discard that live app's state.
    base = request.getfixturevalue('live_app')
    return base


def prepare_controls(store):
    """Render a complete board and dense controls without fitting/preparing music."""
    returning_listener(store, 'vibes', now=1)
    payload = publish_menu(store, 1)
    genres = ['jazz', 'techno', 'trance', 'rock-indie', 'ambient', 'classical']
    payload['fingerprint'] = {'breadth': {'families': dict.fromkeys(genres, 1 / 6), 'breadth': .8},
                              'eras': [[str(year), 1 / 6] for year in range(1960, 2020, 10)],
                              'transient': {}}
    payload['genre_options'] = [{'family': genre, 'label': genre} for genre in genres]
    store.rec_proposals.publish_library_taste_summary({**payload['fingerprint'],
        'genre_options': payload['genre_options'], 'genre_plays': {}}, 1)
    store.settings.set_setting('last_sync_at', '1')
    store.settings.set_setting('onboard_dismissed', '1')


def test_opening_mix_controls_checks_vibes_on_demand(live_app, store, page, monkeypatch):
    prepare_controls(store)
    store.onboarding_progress.path.unlink(missing_ok=True)
    store.onboarding_progress.record(1, used=('listening',), setup_complete=True)
    store.rec_proposals.put_proposals('listening_choices', {'home_format': {'episodes': {'mixes': 1}}}, 1)
    store.tv_preparation.record_draw([])
    evaluated = []

    from yt_playlist.rec import account_growth
    allowed = account_growth.vibes_allowed
    def saved_access(reader, now):
        evaluated.append(now)
        return allowed(reader, now)
    monkeypatch.setattr(account_growth, 'vibes_allowed', saved_access)
    monkeypatch.setattr(type(store.readiness), 'has_vibe_evidence', lambda _reader: True)
    page.route('**/home/growth*', lambda route: route.fulfill(status=503))
    page.goto(live_app + '/')
    launcher = page.get_by_role('button', name='Tune these mixes', exact=True)
    expect(launcher).to_be_visible()
    evaluated.clear()
    store.onboarding_progress.record(2, used=('tv',), usable=('vibes',))
    with page.expect_response('**/home/vibes-access') as result:
        launcher.click()
    assert result.value.json() == {'allowed': True}
    expect(page.get_by_role('tab', name='Vibe', exact=True)).to_have_attribute('aria-selected', 'true')
    assert evaluated


@pytest.mark.parametrize('width', [1440])
def test_earned_mix_vibes_do_not_wait_for_growth(live_app, store, page, width):
    prepare_controls(store)
    page.set_viewport_size({'width': width, 'height': 1080})
    page.route('**/home/growth*', lambda route: route.fulfill(status=503))
    checks = []
    page.on('request', lambda request: checks.append(request.url)
            if '/home/vibes-access' in request.url else None)
    page.goto(live_app + '/')
    page.get_by_role('button', name='Tune these mixes', exact=True).click()
    expect(page.get_by_role('tab', name='Vibe', exact=True)).to_have_attribute('aria-selected', 'true')
    expect(page.locator('#home-vibe-form')).to_be_visible()
    assert not checks, 'Earned access should be included in the initial page'


@pytest.mark.parametrize('width,height,count', [(1280, 720, 3), (1600, 1000, 6)])
def test_vibe_choice_records_visible_presets_before_closing(prepared_vibe_app, store, page, width, height, count):
    from yt_playlist.rec import recurring_vibe_selections as selections

    page.set_viewport_size({'width': width, 'height': height})
    page.goto(prepared_vibe_app + '/')
    page.get_by_role('button', name='Tune these mixes', exact=True).click()
    with page.expect_response('**/home/vibe') as response:
        page.get_by_role('radio', name='Relax', exact=True).click()
    assert response.value.ok, response.value.status
    choice, = selections.observations(store, 0, 10**10)
    assert choice.options == selections.OPTIONS[:count]
    assert choice.selected == 0


def test_vibe_keyboard_choice_preserves_original_positions(prepared_vibe_app, store, page):
    from yt_playlist.rec import recurring_vibe_selections as selections

    page.set_viewport_size({'width': 1280, 'height': 720})
    page.goto(prepared_vibe_app + '/')
    page.get_by_role('button', name='Tune these mixes', exact=True).click()
    natural = page.get_by_role('radio', name='Take it as it comes', exact=True)
    natural.focus()
    with page.expect_response('**/home/vibe') as response:
        natural.press('ArrowRight')
    assert response.value.ok
    choice, = selections.observations(store, 0, 10**10)
    assert choice.options == selections.OPTIONS[:3]
    assert choice.selected == 0


def test_mix_controls_show_session_and_idle_reset_times(live_app, store, page):
    prepare_controls(store)
    page.set_viewport_size({'width': 1440, 'height': 920})
    page.goto(live_app + '/')
    page.get_by_role('button', name='Tune these mixes', exact=True).click()
    dialog = page.get_by_role('dialog', name='Tune these mixes', exact=True)
    note = dialog.locator('.fp-footer .section-note')
    for tab in ('Vibe', 'Genre focus', 'Nerd out'):
        dialog.get_by_role('tab', name=tab, exact=True).click()
        expect(note).to_contain_text('Resets when your listening session ends, '
                                     'or after 30 minutes if you don’t start listening.')
        expect(note).to_be_in_viewport(ratio=1)


@pytest.fixture
def published_vibe_controls(store, monkeypatch, unlocked_home_controls):
    """Exercise post-unlock UI consumers with controlled, already prepared music.

    The persistence/reset and genre-focus journeys below retain real ranking.
    These cases test browser lifecycle, not numerical selection or readiness.
    Routes, settings, cache publication, templates and HTMX still run normally.
    """
    prepare_controls(store)
    service = home_cards.HomeCards(store, home_prepared._NoJobs(), logging.getLogger(__name__))
    from yt_playlist.rec import taste_analysis
    prepared = home_cards.HomeCards.live(store, home_prepared._NoJobs(), logging.getLogger(__name__),
        taste_analysis.library_summary(store)).cards(home_cards.CardsRequest(1, record=False))
    assert len(prepared.protos) == 4 and not prepared.preparing

    def ready_cards(service, request):
        result = deepcopy(prepared)
        result.epoch = home_cards._epoch(service.store, 'cards')
        result.vibe = home_vibe.current(service.store, request.now)
        for proto in result.protos:
            proto['recipe']['vibe'] = result.vibe
        return result

    monkeypatch.setattr(home_cards.HomeCards, 'cards', ready_cards)


@pytest.fixture
def live_mix_tapes(monkeypatch, published_vibe_controls):
    def prepared_menu_used(*args, **kwargs):
        pytest.fail('Live Mix Tapes used a prepared menu')

    for name in ('load', 'peek', 'cards', 'remember', 'prepare_mixes'):
        assert not hasattr(home_prepared, name)


def test_mix_preview_curve_is_visible_behind_the_caption(live_mix_tapes, live_app, store, page):
    from yt_playlist.core import playback_curves
    from yt_playlist.web.routes.bridge import _curve_root

    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.route('https://i.ytimg.com/**', lambda route: route.fulfill(
        path='tests/browser/fixtures/tiny.png', content_type='image/png'))
    page.goto(live_app)
    page.get_by_role('tab', name='Mix tapes', exact=True).click()
    card = page.locator('#home-mode-cards > .gen-card').first
    track = card.locator('[data-tracks]').evaluate('body => JSON.parse(body.dataset.tracks)[0]')
    recording = track['recording_id'] or store.tracks.recording_for_source(track['video_id'])
    playback_curves.add_levels(_curve_root(store), recording, [(i, .25, .5) for i in range(100)], bucket_count=100)
    card.locator('.gen-poster-cell').first.click()
    caption = card.locator('.gen-meta').first
    expect(caption).to_be_visible()
    expect(caption).to_have_css('background-image', re.compile('data:image/svg'))
    painted = caption.screenshot(animations='disabled')
    caption.evaluate("el => el.style.setProperty('background-image', 'none', 'important')")
    assert caption.screenshot(animations='disabled') != painted


def test_live_home_and_vibe_return_cards_without_a_separate_mix_screen(
        live_mix_tapes, live_app, store, page):
    page.route('https://i.ytimg.com/**', lambda route: route.abort())
    paths = []
    page.on('request', lambda request: paths.append(request.url.removeprefix(live_app)))
    pending = []
    page.route('**/home/vibe', lambda route: pending.append(route))

    page.goto(live_app)
    board = page.locator('#home-mode-cards')
    expect(board.locator('.gen-card')).to_have_count(4, timeout=15000)
    page.get_by_role('button', name='Tune these mixes', exact=True).click()
    page.get_by_role('radio', name='Relax', exact=True).check()
    feedback = page.locator('#home-vibe-feedback')
    expect(feedback).to_have_attribute('data-state', 'saving')
    card = board.locator('.gen-card').first
    expect(card.locator('.gen-poster')).to_be_enabled()
    expect(board.locator('.gen-focus:visible, .gen-back:visible')).to_have_count(0)

    with page.expect_response('**/home/vibe') as result:
        pending[0].continue_()
    assert result.value.ok
    assert 'data-vibe="relax"' in result.value.text()
    assert 'x-home-vibe-request' not in result.value.headers
    expect(board).to_have_attribute('data-vibe', 'relax')
    expect(feedback).not_to_be_visible()
    assert store.settings.get_setting(home_vibe.SETTING) == 'relax'
    assert store.rec_proposals.vibe_request() is None

    page.reload()
    expect(board).to_have_attribute('data-vibe', 'relax', timeout=15000)
    expect(board.locator('.gen-card')).to_have_count(4, timeout=15000)
    page.unroute('**/home/vibe')
    page.get_by_role('button', name='Tune these mixes', exact=True).click()
    page.get_by_role('radio', name='Take it as it comes', exact=True).check()
    expect(board).to_have_attribute('data-vibe', '')
    expect(feedback).not_to_be_visible()
    assert store.settings.get_setting(home_vibe.SETTING) is None
    assert not any(path.startswith(('/home/vibe/status', '/home/cards')) for path in paths)


def test_mix_preview_opens_without_saving_or_playing_and_returns_to_all_mixes(
        live_mix_tapes, live_app, page, output_path):
    artwork_files = sorted((Path(__file__).resolve().parents[2]
        / 'src/yt_playlist/web/static/vibes').glob('*.webp'))
    page.route('https://i.ytimg.com/**', lambda route: route.fulfill(
        content_type='image/webp', path=artwork_files[sum(route.request.url.encode()) % len(artwork_files)]))
    mutations = []
    page.on('request', lambda request: mutations.append(request.url)
            if request.url.endswith(('/home/generate', '/play', '/api/music/play')) else None)
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app)
    page.get_by_role('tab', name='Mix tapes', exact=True).click()
    card = page.locator('#home-mode-cards > .gen-card').first
    tracks = card.locator('[data-tracks]').evaluate('body => JSON.parse(body.dataset.tracks)')
    assert tracks
    for entry, viewport in (('artwork', (1440, 1000)), ('keyboard', (1920, 1080))):
        page.set_viewport_size(dict(zip(('width', 'height'), viewport)))
        if entry == 'artwork':
            card.locator('.gen-poster-cell').first.click()
        else:
            card.locator('.gen-concept').focus()
            page.keyboard.press('Enter')
        expect(card.locator('.gen-focus')).to_be_visible()
        expect(page.locator('#home-mode-cards > .gen-card:visible')).to_have_count(1)
        expect(card.locator('.gen-title')).to_have_text([track['title'] for track in tracks])
        expect(card.locator('.gen-artist')).to_have_text([track['artist'] for track in tracks])
        expect(card.locator('.gen-th[data-thumbnail-kind="track"]')).to_have_count(len(tracks))
        artwork = card.locator('.gen-th').evaluate_all('''nodes => nodes.map(node => {
            const rect = node.getBoundingClientRect();
            const row = node.closest('.gen-row').getBoundingClientRect();
            return {width: rect.width, height: rect.height, row_height: row.height};
        })''')
        assert all(item['width'] > 0 and abs(item['width'] - item['height']) < 1
                   for item in artwork), artwork
        assert all(item['row_height'] >= item['height'] for item in artwork), artwork
        assert card.locator('[data-tracks]').evaluate('body => JSON.parse(body.dataset.tracks)') == tracks
        expect(card.locator('.gen-play')).to_be_focused()
        header, play = card.locator('.gen-head').bounding_box(), card.locator('.gen-play').bounding_box()
        assert header['y'] <= play['y'] and play['y'] + play['height'] <= header['y'] + header['height']
        page.screenshot(path=Path(output_path) / f'mix-preview-{entry}.png', full_page=True)
        assert not mutations
        card.get_by_role('button', name='Back to all mixes', exact=True).click()
        expect(page.locator('#home-mode-cards > .gen-card:visible')).to_have_count(4)
        expect(card.locator('.gen-focus')).not_to_be_visible()
        expect(card.locator('.gen-poster')).to_be_focused()
    assert not mutations


@pytest.mark.parametrize('viewport', [(1440, 1000)])
def test_mix_play_is_centered_on_thumbnail_grid_for_hover_and_keyboard(
        live_mix_tapes, live_app, page, output_path, viewport):
    page.set_viewport_size(dict(zip(('width', 'height'), viewport)))
    # Loaded artwork makes the four-thumbnail intersection visible in captures.
    artwork = sorted((Path(__file__).resolve().parents[2]
        / 'src/yt_playlist/web/static/vibes').glob('*.webp'))
    page.route('https://i.ytimg.com/**', lambda route: route.fulfill(
        content_type='image/webp', path=artwork[sum(route.request.url.encode()) % len(artwork)]))
    page.goto(live_app)
    mix_tab = page.get_by_role('tab', name='Mix tapes', exact=True)
    mix_tab.click()
    cards = page.locator('#home-mode-cards > .gen-card')
    expect(cards).to_have_count(4)
    page.evaluate('''() => Promise.all(document.getAnimations().filter(
      animation => Number.isFinite(animation.effect.getTiming().iterations)
    ).map(animation => animation.finished.catch(() => {})))''')

    for index in range(4):
        card = cards.nth(index)
        play = card.get_by_role('button', name='Save and play this mix', exact=True)
        page.mouse.move(0, 0)
        mix_tab.focus()
        expect(play).to_have_css('opacity', '0')
        card.locator('.gen-poster-cell').first.hover()
        expect(play).to_have_css('opacity', '1')
        card.locator('.gen-concept').hover()
        geometry = play.evaluate('''button => {
          const artwork = button.closest('.gen-card').querySelector('.gen-poster').getBoundingClientRect();
          const play = button.getBoundingClientRect();
          const x = artwork.x + artwork.width / 2, y = artwork.y + artwork.height / 2;
          const target = document.elementFromPoint(x, y);
          return {dx: play.x + play.width / 2 - x, dy: play.y + play.height / 2 - y,
            clickable: target === button || button.contains(target)};
        }''')
        assert abs(geometry['dx']) <= .5 and abs(geometry['dy']) <= .5, geometry
        assert geometry['clickable'], geometry
        page.screenshot(path=Path(output_path) / f'mix-play-hover-{index}.png', full_page=True)

        page.mouse.move(0, 0)
        expect(play).to_have_css('opacity', '0')
        card.locator('.gen-poster-cell').first.hover()
        expect(play).to_have_css('opacity', '1')
        page.mouse.move(0, 0)
        expect(play).to_have_css('opacity', '0')
        card.locator('.gen-poster').focus()
        expect(play).to_have_css('opacity', '1')
        page.keyboard.press('Tab')
        expect(play).to_be_focused()
        expect(play).to_have_css('opacity', '1')
    page.screenshot(path=Path(output_path) / 'mix-play-keyboard.png', full_page=True)


def test_mix_play_remains_centered_on_artwork_after_returning_to_the_tab(live_mix_tapes, live_app, page):
    page.route('https://i.ytimg.com/**', lambda route: route.abort())
    page.goto(live_app)
    mix_tab = page.get_by_role('tab', name='Mix tapes', exact=True)
    mix_tab.click()
    card = page.locator('#home-mode-cards > .gen-card').first
    play = card.locator('.gen-play')
    card.locator('.gen-poster-cell').first.hover()
    expect(play).to_have_css('opacity', '1')
    page.get_by_role('tab', name='Needs attention', exact=True).click()
    expect(card).not_to_be_visible()
    mix_tab.click()
    card.locator('.gen-poster-cell').first.hover()
    expect(play).to_have_css('opacity', '1')
    artwork, button = card.locator('.gen-poster').bounding_box(), play.bounding_box()
    assert abs(button['x'] + button['width'] / 2 - artwork['x'] - artwork['width'] / 2) <= .5
    assert abs(button['y'] + button['height'] / 2 - artwork['y'] - artwork['height'] / 2) <= .5


def test_live_vibe_applies_when_an_unconfirmed_mix_save_ends(live_mix_tapes, live_app, page):
    page.route('https://i.ytimg.com/**', lambda route: route.abort())
    page.goto(live_app)
    board = page.locator('#home-mode-cards')
    old_card = board.locator('.gen-card').first
    old_card.evaluate('card => card.dataset.generationPending = "true"')

    page.get_by_role('button', name='Tune these mixes', exact=True).click()
    with page.expect_response('**/home/vibe') as response:
        page.get_by_role('radio', name='Energize', exact=True).check()
    assert response.value.ok
    feedback = page.locator('#home-vibe-feedback')
    expect(feedback).not_to_be_visible()
    expect(board).to_have_attribute('data-vibe', '')

    old_card.evaluate('''card => generationFailure({node: card, context: generationContext(card)})''')
    expect(board).to_have_attribute('data-vibe', 'energize')
    expect(feedback).not_to_be_visible()
    expect(board.locator('.gen-card')).to_have_count(4)


def test_live_vibe_banner_is_visible_only_during_the_request(live_mix_tapes, live_app, page):
    page.route('https://i.ytimg.com/**', lambda route: route.abort())
    polls = []
    page.on('request', lambda request: polls.append(request.url) if '/home/vibe/status' in request.url else None)
    requests = []
    page.route('**/home/vibe', lambda route: requests.append(route))
    page.goto(live_app)
    board = page.locator('#home-mode-cards')
    feedback = page.locator('#home-vibe-feedback')
    expect(feedback).not_to_be_visible()

    for outcome in ('abort', 'success'):
        page.get_by_role('button', name='Tune these mixes', exact=True).click()
        page.get_by_role('radio', name='Lift my mood', exact=True).check()
        expect(feedback).to_be_visible()

        route = requests.pop()
        if outcome == 'success':
            with page.expect_response('**/home/vibe') as response:
                route.continue_()
            assert response.value.ok
            expect(board).to_have_attribute('data-vibe', 'uplift')
        else:
            with page.expect_event('requestfailed', lambda request: request.url.endswith('/home/vibe')):
                route.abort()
            expect(board).to_have_attribute('data-vibe', '')
        expect(feedback).not_to_be_visible()
        # Even if a separate handler leaves its visibility flag set, the banner
        # must disappear when HTMX releases the request indicator.
        feedback.evaluate('banner => { banner.hidden = false; }')
        expect(feedback).not_to_be_visible()
        expect(board.locator('.gen-card')).to_have_count(4)
        assert not polls


def readiness_fragment(html, *, preparing, notice='', vibe=None):
    """Change only board readiness attributes, preserving the real rendered cards."""
    class BoardTag(HTMLParser):
        opening = None
        attributes = None

        def handle_starttag(self, tag, attrs):
            if tag == 'div' and dict(attrs).get('id') == 'home-mode-cards':
                self.opening = self.get_starttag_text()
                self.attributes = dict(attrs)

    parser = BoardTag()
    parser.feed(html)
    assert parser.opening
    attrs = parser.attributes
    attrs.update({'data-preparing': str(preparing).lower(), 'data-preference-notice': notice})
    if vibe is not None:
        attrs['data-vibe'] = vibe
    if preparing:
        attrs.update({'hx-get': '/home/cards?prepare_attempt=1', 'hx-trigger': 'every 150ms', 'hx-swap': 'outerHTML'})
    else:
        for name in ['hx-get', 'hx-trigger', 'hx-swap']:
            attrs.pop(name, None)
    opening = '<div ' + ' '.join(name if value is None else f'{name}="{escape(value, quote=True)}"'
                                 for name, value in attrs.items()) + '>'
    return html.replace(parser.opening, opening, 1)




def incomplete_board_route(route):
    response = route.fetch()
    route.fulfill(response=response, body=readiness_fragment(response.text(), preparing=True))


def test_vibe_reset_after_reload_does_not_poll_an_old_receipt(live_mix_tapes, live_app, store, page):
    store.rec_proposals.save_vibe_request({'id': 'old-relax', 'vibe': 'relax', 'phase': 'pending'})
    page.route('https://i.ytimg.com/**', lambda route: route.abort())
    requests = []
    page.on('request', lambda request: requests.append(request.url.removeprefix(live_app)))
    page.goto(live_app)
    page.reload()
    board = page.locator('#home-mode-cards')
    expect(board.locator('.gen-card')).to_have_count(4)
    assert page.request.post(live_app + '/home/fingerprint/reset').ok
    page.reload()
    expect(board).to_have_attribute('data-vibe', '')
    expect(board.locator('.gen-card')).to_have_count(4)
    expect(page.locator('#home-vibe-feedback')).to_be_hidden()
    assert not any(url.startswith(('/home/vibe/status', '/home/cards?vibe_request')) for url in requests)


@pytest.mark.parametrize('interruption', ['503'])
def test_board_read_recovery_replaces_the_board_once(live_mix_tapes, live_app, page, stalled_routes, interruption):
    page.route('https://i.ytimg.com/**', lambda route: route.abort())
    page.route(live_app + '/?panel=directions&fragment=1', incomplete_board_route)
    requests = []

    def answer(route):
        requests.append(route.request)
        if len(requests) > 1:
            route.continue_()
        elif interruption == '503':
            route.fulfill(status=503)
        else:
            stalled_routes.append(route)

    page.route('**/home/cards?prepare_attempt=1', answer)
    page.add_init_script('''
        window.boardCount = 0;
        new MutationObserver(() => {
          window.boardCount = Math.max(window.boardCount, document.querySelectorAll('#home-mode-cards').length);
        }).observe(document, {subtree: true, childList: true});
        document.addEventListener('htmx:configRequest', event => {
          if (event.detail.path.startsWith('/home/cards?prepare_attempt=')) event.detail.timeout = 750;
        });
    ''')
    page.goto(live_app)
    board = page.locator('#home-mode-cards')
    expect(board).to_have_attribute('data-preparing', 'true')
    expect(board.locator('.gen-card')).to_have_count(4)
    expect(board).to_have_attribute('data-preparing', 'false', timeout=10000)
    expect(board.locator('.gen-card')).to_have_count(4)
    assert len(requests) == 2
    assert page.evaluate('window.boardCount') == 1


def test_latest_vibe_cancels_a_stalled_board_read(live_mix_tapes, live_app, page, stalled_routes):
    page.route('https://i.ytimg.com/**', lambda route: route.abort())
    page.route(live_app + '/?panel=directions&fragment=1', incomplete_board_route)
    background_read = '**/home/cards?prepare_attempt=1'
    page.route(background_read, lambda route: stalled_routes.append(route))
    with page.expect_request(background_read):
        page.goto(live_app)
    board = page.locator('#home-mode-cards')
    expect(board.locator('.gen-card')).to_have_count(4, timeout=15000)

    pending_vibe = []
    page.route('**/home/vibe', lambda route: pending_vibe.append(route))
    page.get_by_role('button', name='Tune these mixes', exact=True).click()
    try:
        with page.expect_event('requestfailed', lambda request: 'prepare_attempt=1' in request.url, timeout=4000):
            page.get_by_role('radio', name='Energize', exact=True).check()
        expect(board).to_have_attribute('data-vibe', '')
        with page.expect_response('**/home/vibe') as applied:
            pending_vibe.pop().continue_()
    finally:
        stalled_routes.extend(pending_vibe)
    assert applied.value.ok
    expect(board).to_have_attribute('data-vibe', 'energize')
    expect(board.locator('.gen-card')).to_have_count(4)
    expect(page.locator('#home-vibe-feedback')).to_be_hidden()


def test_vibe_applies_persists_recovers_from_failure_and_resets(prepared_vibe_app, store, page):
    live_app = prepared_vibe_app
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("https://i.ytimg.com/**", lambda route: route.abort())
    page.goto(live_app)
    expect(page.locator('#home-mode-cards .gen-card')).to_have_count(4)
    expect(page.locator('#home-mode-cards')).to_have_attribute('data-preparing', 'false')
    page.get_by_role("button", name="Tune these mixes", exact=True).click()
    dialog = page.get_by_role("dialog", name="Tune these mixes", exact=True)
    expect(dialog.get_by_role("tab", name="Vibe", exact=True)).to_have_attribute("aria-selected", "true")
    expect(dialog.get_by_role("radio", name="Take it as it comes", exact=True)).to_be_checked()
    expect(dialog.locator(".fp-vibe-card")).to_have_count(7)
    expect(dialog.get_by_role("radio")).to_have_count(7)
    for name in ['Relax', 'Focus', 'Cruise', 'Energize', 'Lift my mood', 'Let off steam']:
        expect(dialog.get_by_role('radio', name=name, exact=True)).to_have_count(1)
    gentle = dialog.get_by_role("radio", name="Relax", exact=True)
    with page.expect_response("**/home/vibe"):
        gentle.check()
    expect(page.locator("#home-mode-cards")).to_have_attribute("data-vibe", "relax")
    expect(dialog).not_to_be_visible()
    expect(page.locator('#home-vibe-feedback')).not_to_be_visible()
    assert store.settings.get_setting(home_vibe.SETTING) == "relax"
    page.reload()
    expect(dialog).not_to_be_visible()
    page.get_by_role('button', name='Tune these mixes', exact=True).click()
    expect(gentle).to_be_checked()
    expect(dialog.get_by_role("tab", name="Vibe", exact=True)).to_have_attribute("aria-selected", "true")
    page.mouse.move(0, 0)
    selected_card = dialog.locator('.fp-vibe-card:has(input:checked) .fp-vibe-content')
    expect(selected_card).to_have_css('opacity', '1')
    expect(selected_card.locator('.fp-vibe-check')).to_have_css('opacity', '1')
    for alternative in dialog.locator('.fp-vibe-card:has(input:not(:checked)) .fp-vibe-content').all():
        expect(alternative).to_have_css('opacity', '0.45')

    before = page.locator('#home-mode-cards [data-tracks]').evaluate_all('cards => cards.map(card => card.dataset.tracks)')
    page.route("**/home/vibe", lambda route: route.fulfill(status=500, body="Unavailable"))
    # A rejected save restores Relax before check() can observe Energize checked.
    with page.expect_response("**/home/vibe") as failed_save:
        dialog.get_by_role("radio", name="Energize", exact=True).click()
    assert failed_save.value.status == 500
    assert parse_qs(failed_save.value.request.post_data)['vibe'] == ['energize']
    expect(dialog).not_to_be_visible()
    expect(page.locator('#home-vibe-feedback')).not_to_be_visible()
    assert page.locator('#home-mode-cards [data-tracks]').evaluate_all('cards => cards.map(card => card.dataset.tracks)') == before
    page.get_by_role('button', name='Tune these mixes', exact=True).click()
    expect(gentle).to_be_checked()
    expect(dialog.locator(".fp-vibe-fields")).to_be_enabled()
    page.unroute("**/home/vibe")
    with page.expect_response("**/home/vibe"):
        dialog.get_by_role("radio", name="Take it as it comes", exact=True).check()
    expect(page.locator("#home-mode-cards")).to_have_attribute("data-vibe", "")
    expect(dialog).not_to_be_visible()
    expect(page.locator('#home-vibe-feedback')).not_to_be_visible()
    page.get_by_role('button', name='Tune these mixes', exact=True).click()
    gentle.check()
    expect(page.locator("#home-mode-cards")).to_have_attribute("data-vibe", "relax")
    page.get_by_role('button', name='Tune these mixes', exact=True).click()
    # Reset closes and replaces the controls on the successful server response.
    with page.expect_response('**/home/fingerprint/reset') as reset:
        dialog.get_by_role("button", name="Reset mix adjustments", exact=True).click()
    assert reset.value.status == 200
    expect(dialog).not_to_be_visible()
    expect(page.locator('#home-vibe-feedback')).not_to_be_visible()
    expect(page.locator('#home-mode-cards')).to_have_attribute('data-vibe', '')
    assert not store.settings.get_setting(home_vibe.SETTING)
    page.get_by_role("button", name="Tune these mixes", exact=True).click()
    expect(dialog.get_by_role("radio", name="Take it as it comes", exact=True)).to_be_checked()
    expect(dialog.locator('[role="tabpanel"]:visible')).to_have_count(1)
    assert not errors


def test_slow_vibe_request_closes_dialog_and_keeps_ready_mixes_usable(
        live_app, page, published_vibe_controls, stalled_routes):
    viewports = [(1440, 1000), (1920, 1080)]
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.route('https://i.ytimg.com/**', lambda route: route.abort())
    page.route('**/home/vibe', lambda route: stalled_routes.append(route))
    page.goto(live_app)
    page.get_by_role('button', name='Tune these mixes', exact=True).click()
    dialog = page.get_by_role('dialog', name='Tune these mixes', exact=True)
    for width, height in viewports:
        page.set_viewport_size({'width': width, 'height': height})
        expect(dialog).to_be_in_viewport()
        capture(page, path=f'build/test-reports/home-discovery-browser/vibe-controls-{width}.png')
    dialog.get_by_role('radio', name='Relax', exact=True).check()
    expect(dialog).not_to_be_visible()
    feedback = page.locator('#home-vibe-feedback')
    expect(feedback).to_have_attribute('data-state', 'saving')
    expect(page.locator('#home-vibe-feedback-title')).to_have_text('Adjusting your mixes for Relax…')
    for width, height in viewports:
        page.set_viewport_size({'width': width, 'height': height})
        expect(feedback).to_be_in_viewport()
        assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
    # Ready offers remain usable while the vibe POST is held at the network boundary.
    card = page.locator('#home-mode-cards .gen-card').first
    expect(card.locator('.gen-poster')).to_be_enabled()
    expect(card.get_by_role('button', name='Save and play this mix', exact=True)).to_be_enabled()
    expect(card.locator('.gen-focus:visible, .gen-back:visible')).to_have_count(0)
    expect(feedback).to_have_attribute('data-state', 'saving')
    expect(feedback).to_be_in_viewport()
    expect(page.locator('#home-vibe-feedback')).to_have_count(1)
    assert len(stalled_routes) == 1
    with page.expect_response('**/home/vibe'):
        stalled_routes[0].continue_()
        stalled_routes.pop()
    # The completed vibe replaces ordinary offers without introducing a playback page.
    expect(card.get_by_role('button', name='Save and play this mix', exact=True)).to_be_enabled()
    expect(page.locator('#home-mode-cards')).to_have_attribute('data-vibe', 'relax')
    expect(feedback).not_to_be_visible()
    for width, height in viewports:
        page.set_viewport_size({'width': width, 'height': height})
        expect(card.locator('.gen-poster')).to_be_visible()
        capture(page, path=f'build/test-reports/home-discovery-browser/home-ready-{width}.png')


def test_vibe_response_excludes_a_dislike_confirmed_before_selection_arrives(
        request, measured_browser_home_store, page, stalled_routes):
    live_app = request.getfixturevalue('live_app')
    page.route('https://i.ytimg.com/**', lambda route: route.abort())
    page.goto(live_app)
    board = page.locator('#home-mode-cards')
    tune = page.get_by_role('button', name='Tune these mixes', exact=True)
    relax = page.get_by_role('radio', name='Relax', exact=True)
    natural = page.get_by_role('radio', name='Take it as it comes', exact=True)

    tune.click()
    relax.check()
    expect(board).to_have_attribute('data-vibe', 'relax')
    track = board.locator('#gen-wheelhouse [data-tracks]').evaluate('card => JSON.parse(card.dataset.tracks)[0]')
    key, video = track['key'], track['video_id']
    assert key and video
    tune.click()
    natural.check()
    expect(board).to_have_attribute('data-vibe', '')

    pending = []
    page.route('**/home/vibe', lambda route: pending.append(route))
    try:
        tune.click()
        relax.check()
        expect(board).to_have_attribute('data-vibe', '')
        expect(board.locator('.gen-card')).to_have_count(4)
        rating = page.request.post(live_app + '/now-playing/rate',
            data={'videoId': video, 'action': 'dislike', 'likeStatus': 'DISLIKE'})
        assert rating.ok and rating.json()['ok']
        assert len(pending) == 1
        with page.expect_response('**/home/vibe') as applied:
            pending.pop().continue_()
    finally:
        stalled_routes.extend(pending)
    assert applied.value.ok
    expect(board).to_have_attribute('data-vibe', 'relax')
    expect(board.locator('.gen-card')).to_have_count(4)
    assert key not in board.locator('[data-tracks]').evaluate_all(
        'cards => cards.flatMap(card => JSON.parse(card.dataset.tracks).map(track => track.key))')














def test_vibe_respects_genre_focus_through_clear_and_expiry(prepared_vibe_app, store, page):
    live_app = prepared_vibe_app
    page.route('https://i.ytimg.com/**', lambda route: route.abort())
    page.clock.install()
    page.goto(live_app)
    page.get_by_role('button', name='Tune these mixes', exact=True).click()
    dialog = page.get_by_role('dialog', name='Tune these mixes', exact=True)
    dialog.get_by_role('tab', name='Genre focus', exact=True).click()
    dialog.get_by_role('checkbox', name='jazz', exact=True).check()
    with page.expect_response('**/home/mix-genres'):
        dialog.get_by_role('button', name='Make mixes', exact=True).click()
    page.get_by_role('button', name='Tune these mixes', exact=True).click()
    dialog.get_by_role('tab', name='Vibe', exact=True).click()
    dialog.get_by_role('radio', name='Relax', exact=True).check()
    row = page.locator('#home-mode-cards')
    expect(row).to_have_attribute('data-vibe', 'relax')
    assert store.rec_proposals.get_proposals('home_genre_request')['include_genres'] == ['jazz']
    assert row.locator('[data-genres]').evaluate_all(
        'els => els.length > 0 && els.every(el => JSON.parse(el.dataset.genres).every(g => g.toLowerCase() === "jazz"))')
    page.get_by_role('button', name='Tune these mixes', exact=True).click()
    dialog.get_by_role('tab', name='Genre focus', exact=True).click()
    expect(dialog.get_by_role('checkbox', name='jazz', exact=True)).to_be_checked()
    expect(dialog.locator('#home-genre-count')).to_have_text('1 genre in the mix.')
    dialog.get_by_role('tab', name='Vibe', exact=True).click()
    with page.expect_response('**/home/vibe') as cleared:
        dialog.get_by_role('radio', name='Take it as it comes', exact=True).check()
    assert cleared.value.ok
    expect(row).to_have_attribute('data-vibe', '')
    assert store.settings.get_setting(home_vibe.SETTING) is None
    expect(row.locator('.gen-card')).to_have_count(4)
    page.get_by_role('button', name='Tune these mixes', exact=True).click()
    expect(dialog.get_by_role('radio', name='Take it as it comes', exact=True)).to_be_checked()
    expect(page.locator('.fp-tuning-dot')).to_be_visible()  # The independent Jazz focus remains active.
    vibe_dot = page.locator('#fp-vibe-tab .fp-tab-dot')
    expect(vibe_dot).to_have_js_property('hidden', True)
    expect(vibe_dot).not_to_be_visible()
    assert row.locator('[data-genres]').evaluate_all(
        'els => els.length > 0 && els.every(el => JSON.parse(el.dataset.genres).every(g => g.toLowerCase() === "jazz"))')
    with page.expect_response('**/home/vibe') as selected:
        dialog.get_by_role('radio', name='Relax', exact=True).check()
    assert selected.value.ok
    expect(row).to_have_attribute('data-vibe', 'relax')
    store.rec_model.set_lean('genre:techno', 1.6, 1)
    store.settings.set_setting(mix_tuning.VIBE_UPDATED_AT_SETTING, str(1 - mix_tuning.TTL_S))
    with page.expect_response('**/home/fingerprint'):
        page.clock.fast_forward(mix_tuning.TTL_S * 1000)
    expect(row).to_have_attribute('data-vibe', '')
    assert store.rec_model.get_lean('genre:techno') == 1.6
    assert store.rec_proposals.get_proposals('home_genre_request')['include_genres'] == ['jazz']
