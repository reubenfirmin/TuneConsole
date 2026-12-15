import pytest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from tests.test_mode_cards_route import prepare_home as prepare_current_home
from tests.home_fixture_support import browser_store, returning_listener
from tests.prepared_fixture_support import prepared_template
from tests.browser.quiet_action_support import (  # noqa: F401 - shared evidence fixture
    action_evidence, assert_quiet_action, fail_action,
)


def prepare_home(store, now=1):
    returning_listener(store, 'mixes', 'albums', now=now)
    prepare_current_home(store, now)


@pytest.fixture(scope='module')
def album_home_template(_pristine_current_schema, genre_candidates_template):
    def build(source):
        genre_candidates_template.restore(source)
        # Match live_app's pre-preparation account/playlist state. Each live
        # consumer later upserts these identities in its own private copy.
        identity = source.accounts.upsert_account('main', None, True)
        source.playlists.upsert_playlist(identity, 'PLZ', 'Old Mix', 3, 'h', 0.0)
        source.settings.set_setting('last_sync_at', '1')
        source.settings.set_setting('onboard_dismissed', '1')
        prepare_home(source, 1)
        assert not source.rec_proposals.get_proposals('album_prepared')

    with prepared_template(_pristine_current_schema, build) as template:
        yield template


@pytest.fixture
def store(browser_store, album_home_template):
    # Restore before live_app starts. Home is prepared, but albums, visibility
    # responses, choices, notes and all subsequent mutations belong to the case.
    album_home_template.restore(browser_store)
    return browser_store


def publish_album_pool(store, items, now=1):
    from yt_playlist.core import album_choice_capture
    from yt_playlist.library import onboarding_evidence
    from yt_playlist.rec import choice_evidence

    store.rec_proposals.put_proposals('album_prepared', {
        'built_at': now,
        'album_pool': store.rec_ledger.evidence().artifact(album_choice_capture.pool(items)),
        'context': choice_evidence.freeze_context(store, {}),
    }, now)
    onboarding_evidence.albums(store, now, {'items': items})


def album_fragment(url):
    path = urlsplit(url)
    query = parse_qs(path.query)
    return path.path == '/' and query.get('panel') == ['album-choices'] and query.get('fragment') == ['1']


def capture_home(page, request, name):
    import os
    if os.getenv('TUNECONSOLE_VISUAL_REVIEW') != '1':
        return
    page.locator('#app-page').evaluate('''async element => {
        await Promise.all(element.getAnimations({subtree: true})
            .filter(animation => Number.isFinite(animation.effect.getTiming().iterations))
            .map(animation => animation.finished.catch(() => {})));
    }''')
    page.screenshot(path=Path(request.config.getoption('output')) / name, full_page=True)


@pytest.mark.parametrize(('unavailable', 'leave'), [
    ('album-choices.js', False), (None, True),
])
def test_long_play_recovers_from_a_temporary_read_failure(live_app, store, page, unavailable, leave, request):
    from playwright.sync_api import expect

    publish_album_pool(store, [
        {'browse_id': f'recovery-{index}', 'title': f'Record {index}',
         'artist': f'Artist {index}', 'year': '2020', 'genre': 'Jazz',
         'classification': 'discovery', 'score': 1 - index / 10} for index in range(4)], 1)
    matches = album_fragment if unavailable is None else (
        lambda url: urlsplit(url).path == f'/static/{unavailable}')
    requests = []

    def fail_once(route):
        requests.append(route.request.url)
        if len(requests) == 1:
            route.fulfill(status=503, body='Temporary service interruption')
        else:
            route.continue_()

    page.route(matches, fail_once)
    page.goto(live_app + '/', wait_until='domcontentloaded')
    assert not requests
    page.evaluate("window.originalPlayer = document.querySelector('.global-now-playing')")
    mix_tapes = page.get_by_role('tab', name='Mix tapes', exact=True)
    expect(page.locator('[data-dash="directions"] .gen-card').first).to_be_visible()
    long_play = page.get_by_role('tab', name='Long play', exact=True)
    with page.expect_response(lambda response: matches(response.url)) as first:
        long_play.click()
    assert first.value.status == 503
    expect(mix_tapes).to_have_attribute('aria-selected', 'true')
    expect(long_play).to_have_attribute('aria-selected', 'false')
    expect(page.locator('[data-dash="directions"] .gen-card').first).to_be_visible()
    if leave:
        mix_tapes.click()
        expect(mix_tapes).to_have_attribute('aria-selected', 'true')
        page.wait_for_timeout(2200)  # Beyond the fragment's first retry interval.
        assert len(requests) == 1
        capture_home(page, request, 'long-play-left-after-failure.png')
        long_play.click()
    expect(page.locator('.album-choice:visible')).to_have_count(4, timeout=7000)
    expect(long_play).to_have_attribute('aria-selected', 'true')
    assert len(requests) == 2
    assert page.evaluate("originalPlayer && originalPlayer === document.querySelector('.global-now-playing')")
    expect(page.locator('#toasts [role="alert"]')).to_have_count(0)
    capture_home(page, request, f'long-play-recovered-{unavailable or "fragment"}-{leave}.png')


def test_leaving_long_play_discards_a_delayed_success(live_app, store, page, request):
    from playwright.sync_api import expect

    publish_album_pool(store, [{
        'browse_id': 'delayed-album', 'title': 'Delayed record',
        'artist': 'Artist', 'genre': 'Jazz', 'classification': 'discovery',
        'score': 1}], 1)
    pending = []

    def hold_response(route):
        pending.append(route)

    page.route(album_fragment, hold_response)
    page.goto(live_app + '/', wait_until='domcontentloaded')
    mix_tapes = page.get_by_role('tab', name='Mix tapes', exact=True)
    long_play = page.get_by_role('tab', name='Long play', exact=True)
    expect(page.locator('[data-dash="directions"] .gen-card').first).to_be_visible()
    with page.expect_request(lambda request: album_fragment(request.url)):
        long_play.click()
    expect(mix_tapes).to_have_attribute('aria-selected', 'true')
    assert len(pending) == 1
    route = pending[0]
    response = route.fetch()
    assert response.ok
    with page.expect_event('requestfailed', predicate=lambda request: album_fragment(request.url)):
        mix_tapes.click()
    route.fulfill(response=response)
    page.wait_for_timeout(2200)
    assert len(pending) == 1
    expect(mix_tapes).to_have_attribute('aria-selected', 'true')
    expect(page.locator('[data-dash="directions"] .gen-card').first).to_be_visible()
    expect(page.get_by_role('heading', name='Delayed record', exact=True)).to_have_count(0)
    capture_home(page, request, 'long-play-discarded-success.png')
    page.unroute(album_fragment, hold_response)
    long_play.click()
    expect(page.get_by_role('heading', name='Delayed record', exact=True)).to_be_visible()
    expect(long_play).to_have_attribute('aria-selected', 'true')
    capture_home(page, request, 'long-play-reopened.png')


@pytest.mark.parametrize("width", [1440])
def test_album_tab_visibility_and_remembered_default(live_app, store, page, width, monkeypatch):
    import json
    import time
    from playwright.sync_api import expect
    from tests.onboarding_support import publish_personal_mix
    from tests.conftest import seed_catalog_track

    returning_listener(store, 'radio', now=1)
    publish_personal_mix(store, now=1)
    seeds = []
    for index in range(4):
        title, artist = f'Radio seed {index}', f'Radio artist {index}'
        key, video_id = f'{title.lower()}|{artist.lower()}', f'album-radio-{index}'
        seed_catalog_track(store, key, title, artist, video_id=video_id)
        seeds.append({'key': key, 'title': title, 'artist': artist, 'video_id': video_id})
    store.settings.set_setting('radio_seed_offer', json.dumps({
        'menu_id': 'album-preference-radio', 'tracks': seeds}))
    store.onboarding_progress.record(1, usable=('radio',))
    albums = [{"browse_id": f"album-{index}", "title": f"Record {index}",
        "artist": f"Artist {index}", "year": "2020", "genre": "Jazz", "thumbnail": None,
        "classification": "discovery", "score": 1 - index / 10} for index in range(4)]
    albums[0]['title'] = 'Global Underground #43: Rotterdam (Unmixed) · A very long album title'
    albums[0]['rationale'] = {'text': 'A possible fit for your “Late nights” playlist.'}
    store.wiki.put('artist:artist 0', 'artist', 'Artist 0', {
        'title': 'Artist 0', 'extract': 'A distinct voice in electronic music.',
        'url': 'https://en.wikipedia.org/wiki/Artist_0'}, 1)
    from tests.conftest import FakeClient
    from tests.test_album_web import _album
    monkeypatch.setattr(FakeClient, 'get_album', lambda self, browse: _album()["MPREb_x"])
    store.album_notes.publish('album-0', {'description': {
        'text': 'An album shaped by intricate rhythms and patient melodic development.',
        'source': 'Discogs release notes', 'url': 'https://www.discogs.com/release/123',
        'acquisition': 'automatic'}, 'rating': {
        'value': 4.3, 'count': 28, 'scale': 5, 'source': 'Discogs community',
        'url': 'https://www.discogs.com/release/123'}, 'retry_at': 1000}, 1)
    for index in range(1, 4):
        store.album_notes.publish(f'album-{index}', {'artwork': {
            'url': f'https://album-images.test/scene-{index}.svg',
            'source_url': 'https://example.com/photographer', 'kind': 'artist',
            'credit': f'Artist {index} · Photographer · CC BY-SA 4.0'}, 'retry_at': 1000}, 1)
    page.route('https://album-images.test/*', lambda route: route.fulfill(
        content_type='image/svg+xml', body='''<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="800"><defs><linearGradient id="g"><stop stop-color="#214653"/><stop offset="1" stop-color="#a67c57"/></linearGradient></defs><path fill="url(#g)" d="M0 0h1200v800H0z"/><circle cx="600" cy="260" r="130" fill="#c3ab8f"/><path d="M290 800v-120a310 310 0 0 1 620 0v120" fill="#253b42"/></svg>'''))
    publish_album_pool(store, albums, 1)
    page.set_viewport_size({"width": width, "height": 1100})
    page.goto(live_app + "/", wait_until='domcontentloaded')
    expect(page.locator("#home-album-choices")).to_be_hidden()
    # A hidden tab was rendered, but browser visibility must not be invented.
    assert not [row for row in store.rec_ledger.evidence().records("response")
                if row["kind"] == "visible" and row["option_id"].startswith("album-")]
    def _choice_items(request):
        data = request.post_data_json or {}
        return data.get('items', [data])

    with page.expect_response(lambda response: response.url.endswith('/home/listening-response')
            and any(item.get('kind') == 'visible' and item.get('option_id', '').startswith('album-')
                    for item in _choice_items(response.request))) as visible:
        page.get_by_role("tab", name="Long play", exact=True).click()
    assert visible.value.ok
    # Visible cards post concurrently; receiving the first response does not
    # establish that the other observations have finished writing.
    deadline = time.monotonic() + 5
    while True:
        observations = store.rec_ledger.evidence().records('response')
        if any(row['kind'] == 'visible' and row['option_id'].startswith('album-')
               for row in observations) or time.monotonic() >= deadline:
            break
        page.wait_for_timeout(25)
    assert any(row['kind'] == 'visible' and row['option_id'].startswith('album-')
               for row in observations), (visible.value.request.post_data_json, observations)
    expect(page.locator(".album-choice")).to_have_count(4)
    expect(page.locator('.album-story-scene img')).to_have_count(3)
    expect(page.locator('.album-choice-play svg:visible')).to_have_count(4)
    expect(page.locator('.album-choice-play')).to_have_text(['', '', '', ''])
    expect(page.locator('.album-choice-facts .gtag')).to_have_count(4)
    expect(page.locator('.album-familiarity')).to_have_count(4)
    expect(page.get_by_role('meter')).to_have_count(0)
    expect(page.get_by_text('Pick a record', exact=True)).to_have_count(0)
    expect(page.get_by_role('button', name='Another set', exact=True)).to_have_count(0)
    alignment = page.locator('.dash-navigation').evaluate("""el => {
      const tab = el.querySelector('[role="tab"][aria-selected="true"]').getBoundingClientRect();
      const icon = el.querySelector('.album-tune').getBoundingClientRect();
      return Math.abs(tab.top + tab.height / 2 - icon.top - icon.height / 2);
    }""")
    assert alignment < 2
    overflow = page.evaluate("""() => Array.from(document.querySelectorAll('#home-album-choices *')).filter(el => {
      const box = el.getBoundingClientRect(); return box.width && box.right > innerWidth + 1;
    }).map(el => ({tag: el.tagName, cls: el.className, right: el.getBoundingClientRect().right})).slice(-15)""")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), overflow
    frames = page.locator('.album-choice').evaluate_all("""cards => cards.map(card => {
        const box = card.getBoundingClientRect();
        return {left:box.left, top:box.top, right:box.right, bottom:box.bottom};
    })""")
    assert all(frames[i]['bottom'] <= frames[i + 1]['top'] for i in range(3))
    if width > 1000:
        assert page.locator('.album-choice--reverse .album-sleeve').bounding_box()['x'] > page.locator('.album-choice--reverse .album-story-copy').bounding_box()['x']
        assert page.locator('.album-choice--inset .album-story-scene').bounding_box()['width'] < 160
    covers = page.locator('.album-choice-art').evaluate_all('nodes => nodes.map(el => el.getBoundingClientRect().width)')
    assert max(covers) - min(covers) < 1
    fonts = page.locator('.album-choice-title').evaluate_all('nodes => nodes.map(el => getComputedStyle(el).fontSize)')
    assert len(set(fonts)) == 1
    expect(page.locator('.album-story-kicker, .album-collection-mark')).to_have_count(0)
    card = page.locator('[data-choice-option="album-0"]')
    expect(card.locator('.album-sleeve-notes')).to_be_visible()
    expect(card.locator('.album-record-note')).to_contain_text('intricate rhythms')
    expect(card.locator('.album-fit-note')).to_have_text('Why you might like it: A possible fit for your “Late nights” playlist.')
    expect(card.locator('.album-note-rating')).to_have_attribute('aria-label', 'Discogs community: 4.3 out of 5, 28 ratings')
    expect(card.locator('.album-stars-base svg')).to_have_count(5)
    expect(card.locator('.album-stars-fill')).to_have_attribute('style', 'width:86.0%')
    expect(card.locator('a[href*="musicbrainz.org"], a[href*="wikipedia.org"]')).to_have_count(0)
    expect(page.get_by_text('Looking up sleeve notes', exact=False)).to_have_count(0)
    expect(card.locator('.album-inline')).to_be_hidden()
    card.locator('.album-choice-title button').click()
    expect(card.locator('.album-inline .track-table tbody tr.srow')).to_have_count(2)
    expect(card.locator('.album-inline')).to_be_visible()
    expect(card.locator('.album-inline .album-library')).to_have_count(1)
    expect(card.locator('.album-inline').get_by_role('button', name='Save album to library', exact=True)).to_be_visible()
    expect(card.locator('.album-inline-feedback')).to_have_count(0)
    expect(card.get_by_role('link', name='Album page', exact=True)).to_have_count(0)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert card.locator('.track-table').evaluate('''table =>
        Math.max(...[...table.querySelectorAll('thead th')].map(th => th.getBoundingClientRect().bottom)) <=
        table.querySelector('tbody tr').getBoundingClientRect().top + 1''')
    card.locator('.album-inline th').filter(has_text='Song').click()
    expect(card.locator('.album-inline .sort-indicator.is-ascending')).to_have_count(1)
    assert page.url == live_app + '/#album-choices'
    card.get_by_role('button', name='Close album', exact=True).click()
    expect(card.locator('.album-inline')).to_be_hidden()
    card.locator('.album-choice-title button').click()
    expect(card.locator('.album-inline .track-table tbody tr.srow')).to_have_count(2)
    # Exercise actual htmx request IDs: two deliberate clicks from one held menu differ.
    requests = []
    def capture(route):
        requests.append(parse_qs(route.request.post_data))
        route.fulfill(status=204)
    page.route('**/album/play', capture)
    for _ in range(2):
        with page.expect_response(lambda response: response.url.endswith('/album/play')):
            page.locator('.album-choice-play').first.click()
    assert len(requests) == 2
    assert requests[0]['action_id'][0] != requests[1]['action_id'][0]
    assert requests[0]['opportunity_id'] == requests[1]['opportunity_id']
    # The explicit preference is shared across visits, including fresh URLs without a hash.
    assert all(page.request.get(live_app + '/home/growth').json()['ready_formats'].values())
    assert page.evaluate("""async () => (await fetch('/home/format', {method:'POST',
        headers:{'Content-Type':'application/x-www-form-urlencoded'}, body:'format=albums'})).status""") == 204
    assert store.settings.get_setting('home_format') == 'albums'
    page.goto(live_app + "/", wait_until='domcontentloaded')
    expect(page.get_by_role("tab", name="Long play", exact=True)).to_have_attribute("aria-selected", "true")
    card.locator('.album-choice-title button').click()
    artist = card.locator('.album-inline tbody tr.srow a.alink').first
    target = artist.get_attribute('href')
    artist.click()
    expect(page).to_have_url(live_app + target)


@pytest.mark.parametrize('delayed', [True])
def test_album_tuner_keyboard_apply_reset_and_recorded_policy(live_app, store, page, delayed, action_evidence, request):
    from playwright.sync_api import expect
    from tests.rec.test_album_menu import records
    from yt_playlist.rec import album_tuning, choice_evidence

    for album in records()[:6]:
        store.collection.add_saved_album({**album, 'browse': album['browse_id']})
    publish_album_pool(store, records(), 1)
    pending = []
    page.set_viewport_size({'width': 1440, 'height': 1100})
    if delayed:
        page.route(album_fragment, lambda route: pending.append(route))
        with page.expect_request(lambda request: album_fragment(request.url)):
            page.goto(live_app + '/#album-choices', wait_until='domcontentloaded')
    else:
        page.goto(live_app + '/#album-choices', wait_until='domcontentloaded')
    tune = page.get_by_role('button', name='Adjust album parameters')
    if delayed:
        expect(page.get_by_role('tab', name='Mix tapes', exact=True)).to_have_attribute('aria-selected', 'true')
        expect(page.get_by_role('tab', name='Long play', exact=True)).to_have_attribute('aria-selected', 'false')
        expect(page.locator('[data-dash="directions"] .gen-card').first).to_be_visible()
        expect(tune).to_be_hidden()
        assert len(pending) == 1
        capture_home(page, request, 'long-play-delayed-tuner.png')
        with page.expect_response(lambda response: album_fragment(response.url)) as loaded:
            pending.pop().continue_()
        assert loaded.value.ok
    expect(page.get_by_role('tab', name='Long play', exact=True)).to_have_attribute('aria-selected', 'true')
    expect(tune).to_be_enabled()
    tune.click()
    dialog = page.get_by_role('dialog', name='Long play')
    expect(dialog).to_be_visible()
    expect(dialog.get_by_role('slider')).to_have_count(1)
    expect(dialog.get_by_text('Use these settings for 4 hours.', exact=True)).to_be_visible()
    slider = dialog.get_by_role('slider', name='Comfort to Novelty')
    slider.focus()
    slider.press('End')
    dialog.get_by_label('Jazz', exact=True).check()
    failed = []
    for kind in ('plaintext', 'network', 'json'):
        def unavailable(route, kind=kind):
            failed.append(parse_qs(route.request.post_data))
            fail_action(route, kind)
        page.route('**/home/album-choices/tune', unavailable)
        dialog.get_by_role('button', name='Apply', exact=True).click()
        expect(dialog.get_by_role('status')).to_have_text('Changes not confirmed. Your choices are kept here.')
        expect(dialog.get_by_role('button', name='Apply', exact=True)).to_be_enabled()
        expect(slider).to_have_value('100')
        expect(dialog.get_by_label('Jazz', exact=True)).to_be_checked()
        assert_quiet_action(page)
        page.unroute('**/home/album-choices/tune', unavailable)
    assert len(failed) == 3
    assert all(body['novelty'] == ['100'] and body['genre'] == ['jazz'] for body in failed)
    page.screenshot(path=action_evidence + '.png')
    dialog.get_by_role('button', name='Apply', exact=True).click()
    expect(dialog).not_to_be_visible()
    expect(tune).to_be_focused()
    expect(page.locator('.album-choice[data-classification="discovery"], .album-choice[data-classification="familiar_artist"]')).to_have_count(3)
    assert album_tuning.state(store, 1)['values']['novelty'] == 1
    from tests.test_rating_capture import eventually
    eventually(lambda: any(row['format'] == 'albums'
                           and all(item['genre'] == 'Jazz' for item in row['options'])
                           for row in store.rec_ledger.evidence().records('opportunity')))
    offers = store.rec_ledger.evidence().records('opportunity')
    offer = next(row for row in offers if row['format'] == 'albums'
                 and all(item['genre'] == 'Jazz' for item in row['options']))
    policy = offer['album_menu']
    assert policy['genres'] == ['jazz'] and policy['discovery_requested'] == 4
    assert policy['discovery_offered'] == 3
    old_offer = offer['id']
    tune.click()
    dialog.get_by_role('button', name='Refresh selection', exact=True).click()
    expect(dialog).not_to_be_visible()
    eventually(lambda: any(row['id'] != old_offer
                           for row in store.rec_ledger.evidence().records('opportunity')
                           if row['format'] == 'albums'))
    tune.click()
    dialog.get_by_role('button', name='Reset', exact=True).click()
    dialog.get_by_role('button', name='Apply', exact=True).click()
    expect(dialog).not_to_be_visible()
    assert album_tuning.state(store, 1)['remaining'] == 0
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_album_tab_recovers_when_preparation_finishes_after_initial_load(live_app, store, page):
    from playwright.sync_api import expect

    assert not store.rec_proposals.get_proposals('album_prepared')
    page.goto(live_app + '/', wait_until='domcontentloaded')
    page.get_by_role('tab', name='Long play', exact=True).click()
    album_trigger = (
        "every 3s [document.visibilityState === 'visible' && "
        "document.getElementById('home-album-choices')?.offsetParent !== null]"
    )
    expect(page.locator('#home-album-choices')).to_have_attribute('hx-trigger', album_trigger)
    publish_album_pool(store, [
        {'browse_id': f'late-{index}', 'title': f'Late record {index}',
         'artist': f'Artist {index}', 'year': '2020', 'genre': 'Jazz',
         'classification': 'discovery', 'score': 1 - index / 10}
        for index in range(4)], 1)
    expect(page.locator('.album-choice')).to_have_count(4, timeout=8000)
    expect(page.locator('#home-album-choices[hx-trigger]')).to_have_count(0)
