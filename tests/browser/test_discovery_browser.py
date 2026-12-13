"""Discovery counts require exposure, including when tabs, polls, and grid clamps hide tiles."""
from pathlib import Path

import pytest
from playwright.sync_api import expect
from tests.browser_clock_support import discovery_dwell, discovery_interval
from tests.home_fixture_support import publish_menu, returning_listener
from tests.visual_support import capture
from yt_playlist.rec import home_prepared
from yt_playlist.composition import pool_composition

pytestmark = pytest.mark.usefixtures('unlocked_home_controls')


@pytest.mark.parametrize("width", [1440])
def test_only_visible_discovery_tiles_count_once_per_offer(live_app, store, page, width, tmp_path):
    store.settings.set_setting("last_sync_at", "1")
    returning_listener(store, 'mixes')
    for i in range(15):
        store.discovery.upsert_discovered_album(f"album{i}", f"Artist {i}", f"Album {i}", "2026", None, 1.0)
    store.discovery.upsert_discovered_artist("New artist", 1.0, [], [], None, 1.0)
    publish_menu(store, 1)
    assert home_prepared.prepare_discovery(store, 1) is not None
    requests = []
    page.on("request", lambda request: requests.append(request.url))
    page.set_viewport_size({"width": width, "height": 1000})
    page.clock.install()
    page.goto(f"{live_app}/")
    expect(page.get_by_role("tab", name="Mix tapes", exact=True)).to_be_visible()
    tiles = page.locator("#album-grid > [data-discovery-id]")
    expect(tiles).to_have_count(0)
    assert not any('panel=discover&fragment=1' in url or url.endswith('/home/discovery') for url in requests)
    assert all(a["offered_count"] == 0 for a in store.discovery.get_discovered_albums())

    with page.expect_response('**/?panel=discover&fragment=1') as opened:
        page.get_by_role("tab", name="Discover", exact=True).click()
        page.clock.run_for(50)  # Deliver Alpine's deferred panel reveal under the paused clock.
    assert opened.value.ok
    expect(tiles).to_have_count(15)
    tiles.first.scroll_into_view_if_needed()
    discovery_dwell(page, tiles.first)
    from tests.test_rating_capture import eventually
    eventually(lambda: any(a["offered_count"] > 0 for a in store.discovery.get_discovered_albums()))
    shown = {a["browse_id"]: a["offered_count"] for a in store.discovery.get_discovered_albums()}
    assert any(shown.values()) and max(shown.values()) == 1
    hidden_ids = tiles.evaluate_all("tiles => tiles.filter(t => !t.getClientRects().length).map(t => t.dataset.discoveryId)")
    assert all(shown[item_id] == 0 for item_id in hidden_ids)

    with page.expect_response('**/home/discovery'):
        page.evaluate("""() => htmx.ajax('GET', '/home/discovery', {
            target: '#home-discovery', swap: 'outerHTML'})""")
    expect(tiles).to_have_count(15)
    discovery_interval(page, tiles.first)
    assert max(a["offered_count"] for a in store.discovery.get_discovered_albums()) == 1
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    capture(page, path=tmp_path / f"discovery-{width}.png", full_page=True)
    artist = page.locator("#new-artist-grid [data-discovery-id]").first
    artist.scroll_into_view_if_needed()
    # The artist can already have satisfied its dwell while the album page was
    # visible during the preceding controlled interval.
    if not page.evaluate('''tile => discoveryExposure?.seen.has(
      exposureSubject(tile).key)''',
      artist.element_handle()):
        discovery_dwell(page, artist)
    from tests.test_rating_capture import eventually
    eventually(lambda: store.discovery.get_discovered_artists()[0]["offered_count"] == 1)
    assert store.discovery.get_discovered_artists()[0]["offered_count"] == 1

    # A new browser page reports visibility again, but the unchanged prepared
    # recommendation must retain its count and first exposure date.
    # This single artist stays visible when Home rotates the larger album grid.
    target_id = artist.get_attribute('data-discovery-id')
    target = page.locator(f'#new-artist-grid > [data-discovery-id="{target_id}"]')
    before = store.discovery.get_discovered_artists()[0]
    page.goto(f'{live_app}/?panel=discover#discover')
    expect(target).to_be_visible()
    target.scroll_into_view_if_needed()
    discovery_dwell(page, target)
    reloaded = store.discovery.get_discovered_artists()[0]
    assert (reloaded['offered_count'], reloaded['first_shown']) == (before['offered_count'], before['first_shown'])

    # Publishing and then displaying a new recommendation can count again.
    assert home_prepared.prepare_discovery(store, 2) is not None
    with page.expect_response('**/home/discovery'):
        page.evaluate("""() => htmx.ajax('GET', '/home/discovery', {
            target: '#home-discovery', swap: 'outerHTML'})""")
    target.scroll_into_view_if_needed()
    discovery_dwell(page, target)
    eventually(lambda: store.discovery.get_discovered_artists()[0]['offered_count'] == before['offered_count'] + 1)
    offered_again = store.discovery.get_discovered_artists()[0]
    assert offered_again['offered_count'] == before['offered_count'] + 1
    assert offered_again['first_shown'] == before['first_shown']


@pytest.mark.parametrize('failure', ('http', 'lost-response'))
def test_visible_discovery_tile_retries_a_failed_impression_without_scrolling(live_app, store, page, failure):
    store.settings.set_setting("last_sync_at", "1")
    returning_listener(store, 'mixes')
    for i in range(15):
        store.discovery.upsert_discovered_album(f"album{i}", f"Artist {i}", f"Album {i}", "2026", None, 1.0)
    publish_menu(store, 1)
    assert home_prepared.prepare_discovery(store, 1) is not None

    attempts = []
    allow_success = {"value": False}

    def respond(route):
        attempts.append(route.request.post_data_json)
        if allow_success["value"]:
            route.continue_()
        else:
            if failure == 'lost-response':
                assert route.fetch().status == 204
            route.fulfill(status=503, body="")

    page.route('**/discovery/impressions', respond)
    page.set_viewport_size({"width": 1440, "height": 1000})
    page.clock.install()
    page.goto(f"{live_app}/")
    with page.expect_response('**/?panel=discover&fragment=1'):
        page.get_by_role("tab", name="Discover", exact=True).click()
        page.clock.run_for(50)
    tile = page.locator("#album-grid > [data-discovery-id]").first
    tile.scroll_into_view_if_needed()
    target_id = tile.get_attribute('data-discovery-id')
    page.clock.run_for(50)
    page.wait_for_function('tile => discoveryExposure?.timers.has(tile)',
                           arg=tile.element_handle(), polling=20)
    def target_response(status):
        return (lambda response: response.url.endswith('/discovery/impressions')
                and response.status == status
                and target_id in (response.request.post_data_json or {}).get('ids', ()))

    with page.expect_response(target_response(503)):
        page.clock.fast_forward(1000)
    page.wait_for_function('tile => discoveryExposure?.timers.has(tile)',
                           arg=tile.element_handle(), polling=20)
    assert any(target_id in attempt['ids'] for attempt in attempts)
    if failure == 'http':
        assert all(album["offered_count"] == 0 for album in store.discovery.get_discovered_albums())

    allow_success["value"] = True
    with page.expect_response(target_response(204)):
        page.clock.fast_forward(5000)
    assert tile.evaluate('tile => discoveryExposure.visible.has(tile)')
    assert sum(target_id in attempt['ids'] for attempt in attempts) >= 2
    from tests.test_rating_capture import eventually
    eventually(lambda: any(album['browse_id'] == target_id and album['offered_count'] == 1
                           for album in store.discovery.get_discovered_albums()))
    assert any(album["offered_count"] > 0 for album in store.discovery.get_discovered_albums())
    assert tile.evaluate('''tile => discoveryExposure.seen.has(
        exposureSubject(tile).key)''')
    target = next(album for album in store.discovery.get_discovered_albums() if album['browse_id'] == target_id)
    assert target['offered_count'] == 1
    sent = sum(target_id in attempt['ids'] for attempt in attempts)
    page.clock.fast_forward(35000)
    assert sum(target_id in attempt['ids'] for attempt in attempts) == sent


def test_pool_shows_metadata_charts_above_tracks(live_app, store, page, request):
    store.discovery.upsert_discovered_track("cold", "v1", "Cold Song", "Artist", "Album", '/static/favicon.svg',
                                  "House", "2020", "album", 1 - 3 * 3600,
                                  audio={"bpm": 128.0, "danceability": .7})
    store.enrichment_state.record_enrichment_attempt("cold", "musicbrainz", {"genre": "House"}, now=100)
    store.enrichment_state.record_enrichment_attempt("cold", "deezer", {}, retry=True, now=101)
    store.discovery.upsert_discovered_track("unknown", "v2", "Unknown Song", "Artist", None, None,
                                  None, None, "radio:v", 1 - 29.5 * 86400)
    store.discovery.mark_offered('track', ['cold'], 1 - 3 * 3600)
    store.discovery.mark_offered('track', ['unknown'], 1 - 29.5 * 86400)
    store.discovery.upsert_discovered_track(
        'long', 'v3',
        'Concerning Hobbits (From "The Lord of the Rings: The Fellowship of the Ring" (Excerpt))',
        'The City of Prague Philharmonic Orchestra, Howard Shore', None, '/static/favicon.svg',
        'Contemporary Classical', '2001', 'radio:v', 1)
    page.route('**/api/music/play', lambda route: route.fulfill(json={'status': 'playing'}))
    page.set_viewport_size({"width": 1440, "height": 1000})
    page.goto(f"{live_app}/discovery")
    table = page.get_by_role('table', name='Discovery tracks')
    row = table.locator('tbody tr').filter(has_text='Cold Song')
    expect(table.locator('thead th')).to_have_text(
        ['', 'Song', 'Artist', 'Genre', 'Year', 'Found', 'First shown', 'Plays', 'Times shown', 'Playlists', 'Removal'])
    expect(row.locator('td').nth(3)).to_have_text('House')
    expect(row.locator('td').nth(4)).to_have_text('2020')
    expect(row.locator('td').nth(5)).to_have_text('3h ago')
    expect(row.locator('td').nth(6).locator('time')).to_have_attribute('datetime', '1969-12-31T21:00:01.000Z')
    expect(row.locator('td').nth(6)).to_have_text('1969-12-31')
    expect(row.locator('td').nth(10)).to_have_text('~29d')
    expect(table.locator('tbody tr').filter(has_text='Unknown Song').locator('td').nth(10)).to_have_text('<1d')
    unshown = table.locator('tbody tr').filter(has_text='Concerning Hobbits')
    expect(unshown.locator('td').nth(6)).to_have_text('~')
    expect(unshown.locator('td').nth(10)).to_have_text('~')
    expect(page.get_by_text('not shown yet', exact=False)).to_have_count(0)
    table.get_by_role('button', name='First shown', exact=True).click()
    expect(table.locator('tbody tr').first).to_contain_text('Unknown Song')
    table.get_by_role('button', name='First shown', exact=True).press('Enter')
    expect(table.locator('tbody tr').first).to_contain_text('Concerning Hobbits')
    expect(row.locator('img.pl-thumb')).to_have_attribute('src', '/static/favicon.svg')
    expect(page.get_by_text('Recommendations from outside your library.', exact=True)).to_have_count(0)
    expect(page.get_by_text('Unsaved suggestions are removed', exact=False)).to_have_count(0)
    expect(page.get_by_text('No audio features', exact=True)).to_have_count(0)
    expect(page.get_by_role('button', name='Add to Liked Music')).to_have_count(0)
    table.get_by_role('button', name='Year', exact=True).click()
    expect(table.locator('tbody tr').first).to_contain_text('Unknown Song')
    table.get_by_role('button', name='Year', exact=True).press('Enter')
    expect(table.locator('tbody tr').first).to_contain_text('Cold Song')
    row.hover()
    with page.expect_request('**/api/music/play') as play:
        row.get_by_role('button', name='Play Cold Song', exact=True).click()
    assert play.value.post_data_json == {'kind': 'track', 'id': int(row.get_attribute('data-recording-id'))}
    overview = page.get_by_label("Track pool overview")
    expect(overview).to_be_visible()
    for caption in ("By genre", "By era", "Unenriched"):
        expect(overview.get_by_text(caption, exact=True)).to_be_visible()
    expect(overview.locator(".discovery-chart-total")).to_have_text("1")
    expect(page.get_by_text("Provider details", exact=False)).to_have_count(0)
    evidence = Path(request.config.getoption('output'))
    evidence.mkdir(parents=True, exist_ok=True)
    for width in (1440, 1920, 1024):
        page.set_viewport_size({"width": width, "height": 1000})
        assert overview.bounding_box()["y"] < row.bounding_box()["y"]
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert table.evaluate('table => table.scrollWidth <= table.parentElement.clientWidth')
        assert table.evaluate('table => getComputedStyle(table).tableLayout') == 'fixed'
        assert table.locator('thead th:visible').count() == 11
        page.screenshot(path=evidence / f'discovery-pool-{width}.png', full_page=True)
    page.get_by_role("button", name="Albums (0)").click()
    expect(overview).to_be_hidden()


def test_artist_pool_shows_round_thumbnails_and_preserves_missing_art_space(live_app, store, page, request):
    for artist, thumbnail in (
        ('Artist with artwork', '/static/favicon.svg'),
        ('Artist without artwork', None),
        ('Artist with unavailable artwork', '/missing-artist-art.svg'),
    ):
        store.discovery.upsert_discovered_artist(artist, 1, [], [], thumbnail, 1, genre='House')
    page.goto(live_app + '/artists')
    page.get_by_role('button', name='Tools', exact=True).click()
    page.get_by_role('link', name='Discovery pools', exact=True).click()
    expect(page.get_by_role('heading', name='Discovery Pools', exact=True)).to_be_visible()
    page.get_by_role('button', name='Artists (3)', exact=True).click()
    table = page.get_by_role('table', name='Discovery artists')
    expect(table.locator('thead th')).to_have_text(['Artist', 'Genre', 'Found', 'Times shown', 'Removal'])
    artwork = table.locator('tbody tr').filter(has_text='Artist with artwork')
    image = artwork.locator('img')
    expect(image).to_have_attribute('src', '/static/favicon.svg')
    page.wait_for_function('(image) => image.complete && image.naturalWidth > 0', arg=image.element_handle())
    for artist in ('Artist without artwork', 'Artist with unavailable artwork'):
        expect(table.locator('tbody tr').filter(has_text=artist).locator('img')).to_have_count(0)
    # The page entrance translates the table by fractional pixels.
    page.locator('main').evaluate('''main => Promise.all(main.getAnimations()
        .filter(animation => animation.animationName === 'rise').map(animation => animation.finished))''')
    evidence = Path(request.config.getoption('output'))
    evidence.mkdir(parents=True, exist_ok=True)
    for width in (1440, 1024):
        page.set_viewport_size({'width': width, 'height': 1000})
        slots = table.locator('.pl-cover').evaluate_all('''slots => slots.map(slot => {
          const {width, height, left} = slot.getBoundingClientRect();
          return {width, height, left, radius: getComputedStyle(slot).borderRadius};
        })''')
        assert len(slots) == 3, (width, slots)
        assert all(slot['width'] == slot['height'] > 0 and slot['radius'] == '50%' for slot in slots), (width, slots)
        assert len({slot['left'] for slot in slots}) == 1, (width, slots)
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.screenshot(path=evidence / f'discovery-artists-{width}.png', full_page=True)
    assert all(row['offered_count'] == 0 for row in store.discovery.get_discovered_artists())


def test_album_pool_matches_track_columns_and_keeps_play_and_save(live_app, store, page, request):
    first = store.tracks.upsert_track('first', 'First', 'Artist', None, 10)
    second = store.tracks.upsert_track('second', 'Second', 'Artist', None, 10)
    title = 'An Album with a Long Title (Including the Extended Edition and Bonus Tracks)'
    store.collection.cache_album_tracklist('release', title, 'Artist', '/static/favicon.svg', [],
        entries=[{'entry_id': first}, {'entry_id': second}, {'entry_id': first}], year='2020')
    store.discovery.upsert_discovered_album('release', 'Artist', title, '2020', '/static/favicon.svg', 1,
                                            genre='House')
    store.discovery.upsert_discovered_album('unknown', 'Other Artist', 'Unknown album', None, None, 1)
    store.discovery.mark_offered('album', ['release'], 1)
    page.route('**/api/music/play', lambda route: route.fulfill(json={'status': 'playing'}))
    def confirm_album_save(route):
        from urllib.parse import parse_qs
        form = parse_qs(route.request.post_data)
        route.fulfill(json={'outcome': 'confirmed', 'browse_id': form['browse_id'][0], 'saved': True,
            'owners': [{'account_id': int(form['identity_id'][0]), 'label': 'Main', 'active': True}]})
    page.route('**/collection/save-album', confirm_album_save)
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/discovery')
    page.get_by_role('button', name='Albums (2)', exact=True).click()
    table = page.get_by_role('table', name='Discovery albums')
    expect(table.locator('thead th')).to_have_text([
        '', 'Album', 'Artist', 'Genre', 'Year', 'Songs', 'Found', 'First shown', 'Plays',
        'Times shown', 'Playlists', 'Removal', ''])
    row = table.locator('tbody tr').filter(has_text=title)
    unknown = table.locator('tbody tr').filter(has_text='Unknown album')
    expect(row.locator('td').nth(3)).to_have_text('House')
    expect(row.locator('td').nth(4)).to_have_text('2020')
    expect(row.locator('td').nth(5)).to_have_text('3')
    expect(row.locator('td').nth(8)).to_have_text('0')
    expect(row.locator('td').nth(9)).to_have_text('1')
    expect(row.locator('td').nth(10)).to_have_text('0')
    expect(unknown.locator('td').nth(5)).to_have_text('~')
    expect(unknown.locator('td').nth(7)).to_have_text('~')
    expect(unknown.locator('td').nth(11)).to_have_text('~')
    expect(row.locator('img.pl-thumb')).to_have_attribute('src', '/static/favicon.svg')
    table.get_by_role('button', name='Songs', exact=True).click()
    expect(table.locator('tbody tr').first).to_contain_text('Unknown album')
    table.get_by_role('button', name='Songs', exact=True).press('Enter')
    expect(table.locator('tbody tr').first).to_contain_text(title)
    evidence = Path(request.config.getoption('output'))
    evidence.mkdir(parents=True, exist_ok=True)
    for width in (1440, 1920, 1024):
        page.set_viewport_size({'width': width, 'height': 1000})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        assert table.evaluate('table => table.scrollWidth <= table.parentElement.clientWidth')
        page.screenshot(path=evidence / f'discovery-albums-{width}.png', full_page=True)
    row.hover()
    with page.expect_request('**/api/music/play') as play:
        row.get_by_role('button', name='Play ' + title, exact=True).click()
    assert play.value.post_data_json == {'kind': 'album', 'id': store.collection.album_id('release')}
    with page.expect_request('**/collection/save-album') as save:
        row.get_by_role('button', name='Save', exact=True).click()
    from urllib.parse import parse_qs
    form = parse_qs(save.value.post_data)
    assert form['browse_id'] == ['release'] and int(form['identity_id'][0]) > 0
    expect(row.get_by_role('button', name='Unsave', exact=True)).to_be_enabled()


@pytest.mark.parametrize("width", [1440])
def test_prepared_songs_are_ready_when_discover_opens(live_app, store, page, width, request, monkeypatch):
    from yt_playlist.rec import fresh_pool

    store.settings.set_setting("last_sync_at", "1")
    returning_listener(store, 'mixes')
    for i in range(40):
        store.discovery.upsert_discovered_track(f"new {i}|artist {i}", f"v{i}", f"New song {i}",
            f"Artist {i}", None, None, "Jazz", "2020", "radio:seed", 1)
    pool_composition.prepare_fresh(store, 2)
    assert home_prepared.prepare_discovery(store, 2) is not None
    publish_menu(store, 1)
    # The initial tab fragment must display the saved songs without a follow-up refresh.
    page.route("**/home/discovery", lambda route: route.abort())
    page.route('**/play', lambda route: route.fulfill(json={'ok': True}))
    page.set_viewport_size({"width": width, "height": 1000})
    page.clock.install()
    pause_at = page.clock.pause_at
    pause_times = []

    def delayed_pause(at):
        # Inject protocol latency beyond the old 100 ms scheduling margin.
        # This is a race challenge, not a wait for layout or preparation.
        page.wait_for_timeout(250)
        pause_at(at)
        pause_times.append(at)

    monkeypatch.setattr(page.clock, 'pause_at', delayed_pause)
    page.goto(f"{live_app}/")
    tiles = page.locator("#discovery-track-grid > [data-discovery-id]")
    expect(tiles).to_have_count(0)
    # Some songs also appear in Mix tapes; their existing offers belong to that surface.
    before = {row["identity_key"]: row["offered_count"] for row in store.discovery.get_discovered_tracks()}
    assert store.discovery.repository.track_view_count() == 0

    with page.expect_response('**/?panel=discover&fragment=1') as opened:
        page.get_by_role("tab", name="Discover", exact=True).click()
        page.clock.run_for(50)
    assert opened.value.ok
    expect(page.get_by_role("heading", name="Songs to discover")).to_be_visible()
    expect(tiles).to_have_count(10)
    expect(tiles.first).to_be_visible()
    expect(page.get_by_text("Finding new music for you…", exact=True)).to_have_count(0)
    displayed_key = tiles.first.get_attribute('data-discovery-id')
    displayed = next(row for row in store.discovery.get_discovered_tracks()
                     if row['identity_key'] == displayed_key)
    title = tiles.first.get_by_role('link', name=f"{displayed['title']} {displayed['artist']}", exact=True)
    assert title.get_attribute("href") == f"/track/recording/{displayed['recording_id']}"
    play = tiles.first.get_by_role('link', name='Play ' + displayed['title'], exact=True)
    expect(play).to_have_attribute('href', 'https://music.youtube.com/watch?v=' + displayed['video_id'])
    discovery_dwell(page, tiles.first)
    from tests.test_rating_capture import eventually
    eventually(lambda: max(row["offered_count"] - before[row["identity_key"]]
                           for row in store.discovery.get_discovered_tracks()) == 1)
    deltas = [row["offered_count"] - before[row["identity_key"]] for row in store.discovery.get_discovered_tracks()]
    assert max(deltas) == 1
    discovery_interval(page, tiles.first)
    assert page.evaluate('Date.now() / 1000') == pytest.approx(pause_times[0] + 1.15, rel=0, abs=.001)
    assert max(row['offered_count'] - before[row['identity_key']]
               for row in store.discovery.get_discovered_tracks()) == 1
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    tiles.first.locator('.pl-cover').hover()
    expect(play).to_have_css('opacity', '1')
    discover_url = page.url
    with page.expect_request('**/play') as played:
        play.click()
    assert played.value.post_data_json == {'url': 'https://music.youtube.com/watch?v=' + displayed['video_id']}
    expect(page).to_have_url(discover_url)
    expect(tiles).to_have_count(10)
    assert len(page.context.pages) == 1
    page.screenshot(path=Path(request.config.getoption('output')) / f"discovery-ready-songs-{width}.png", full_page=True)
    title.click()
    expect(page).to_have_url(f"{live_app}/track/recording/{displayed['recording_id']}")
    expect(page.get_by_role('heading', name=displayed['title'], exact=True)).to_be_visible()


def test_visible_discovery_survives_a_model_reset_and_background_refresh(live_app, store, page):
    store.settings.set_setting('last_sync_at', '1')
    returning_listener(store, 'mixes')
    store.discovery.upsert_discovered_album('retained', 'Artist', 'Still here after refresh', '2026', None, 1)
    publish_menu(store, 1)
    assert home_prepared.prepare_discovery(store, 1) is not None
    page.goto(live_app + '/')
    page.get_by_role('tab', name='Discover', exact=True).click()
    tile = page.locator('#album-grid [data-discovery-id="retained"]')
    expect(tile).to_be_visible()
    with store.conn.atomic():
        from yt_playlist.repos import recommendation_invalidation
        recommendation_invalidation.artist_reconciled(store.conn)
    with page.expect_response('**/home/discovery') as refreshed:
        page.evaluate("""() => htmx.ajax('GET', '/home/discovery', {
            target: '#home-discovery', swap: 'outerHTML'})""")
    assert refreshed.value.ok
    expect(tile).to_be_visible()
    expect(page.get_by_text('Finding new music for you…', exact=True)).to_have_count(0)
    capture(page, path='/tmp/tuneconsole-417-discovery-after-refresh.png', full_page=True)
    page.reload()
    page.get_by_role('tab', name='Discover', exact=True).click()
    expect(tile).to_be_visible()


@pytest.mark.parametrize('width', (1440,))
def test_failed_discovery_art_stays_inside_cards(live_app, store, page, width, request):
    from yt_playlist.rec import fresh_pool

    store.settings.set_setting('last_sync_at', '1')
    returning_listener(store, 'mixes')
    failed_art = live_app + '/failed-discovery-art'
    good_art = live_app + '/static/favicon.svg'
    for i in range(15):
        store.discovery.upsert_discovered_album(f'album{i}', f'Artist {i}', f'Album {i}',
            '2026', good_art if i == 0 else failed_art, 1)
    for i in range(10):
        store.discovery.upsert_discovered_artist(f'New artist {i}', 1, [], [], failed_art, 1)
    for i in range(40):
        store.discovery.upsert_discovered_track(f'new {i}|artist {i}', f'v{i}', f'New song {i}',
            f'Artist {i}', None, None, 'Jazz', '2020', 'radio:seed', 1)
    pool_composition.prepare_fresh(store, 2)
    assert home_prepared.prepare_discovery(store, 2) is not None
    publish_menu(store, 1)
    page.route('**/failed-discovery-art', lambda route: route.abort())
    page.route('**/play', lambda route: route.fulfill(json={'ok': True}))
    page.set_viewport_size({'width': width, 'height': 1000})
    page.goto(live_app + '/')
    page.get_by_role('tab', name='Discover', exact=True).click()
    expect(page.locator('#discovery-track-grid .tile').first).to_be_visible()
    # Exercise the real image error handler, including lazy artwork below the fold.
    page.locator('#home-discovery img[src$="/failed-discovery-art"]').evaluate_all(
        "images => images.forEach(image => image.dispatchEvent(new Event('error')))")
    page.evaluate('document.fonts.ready')
    good_image = page.locator('#album-grid img')
    expect(good_image).to_have_count(1)
    good_image.scroll_into_view_if_needed()
    expect(good_image.locator('..').locator('..')).not_to_have_class('tile-cover no-art')
    page.wait_for_function("""() => {
        const image = document.querySelector('#album-grid img');
        return image.complete && image.naturalWidth > 0;
    }""")
    bounds = page.locator('#home-discovery').evaluate('''root => {
        const headings = [...root.querySelectorAll('h2.section')];
        return ['#album-grid', '#new-artist-grid'].map((selector, index) => {
            const cards = [...root.querySelectorAll(selector + ' .tile-cover')]
                .filter(card => card.getClientRects().length);
            const artworkBottom = Math.max(...cards.map(card =>
                card.querySelector('.tile-image').getBoundingClientRect().bottom));
            return {
                overflow: Math.max(...cards.map(card =>
                    card.querySelector('.tile-image').getBoundingClientRect().bottom
                    - card.getBoundingClientRect().bottom)),
                headingGap: headings[index + 1].getBoundingClientRect().top - artworkBottom,
            };
        });
    }''')
    assert all(item['overflow'] <= 1 and item['headingGap'] >= 12 for item in bounds), bounds
    assert page.locator('#discovery-track-grid .tile').evaluate_all('''tiles => tiles.every(tile => {
        const card = tile.getBoundingClientRect();
        const art = tile.querySelector('.tile-image').getBoundingClientRect();
        return art.left >= card.left - 1 && art.right <= card.right + 1
            && art.bottom <= card.bottom + 1;
    })''')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    song = page.locator('#discovery-track-grid .tile').first
    song.locator('.pl-cover').hover()
    play = song.get_by_role('link', name='Play New song 0', exact=True)
    expect(play).to_have_css('opacity', '1')
    expect(play).to_have_attribute('href', 'https://music.youtube.com/watch?v=v0')
    with page.expect_request('**/play') as played:
        play.click()
    assert played.value.post_data_json == {'url': 'https://music.youtube.com/watch?v=v0'}
    assert len(page.context.pages) == 1
    page.screenshot(path=Path(request.config.getoption('output')) / f'discovery-failed-art-{width}.png', full_page=True)


def test_missing_artist_art_appears_on_the_existing_discover_page(live_app, store, page, monkeypatch):
    from types import SimpleNamespace
    from yt_playlist.rec import discover
    from yt_playlist.rec.rec_worker import RecWorker

    store.settings.set_setting('last_sync_at', '1')
    returning_listener(store, 'mixes')
    store.discovery.upsert_discovered_artist('New artist', 1, [], [], None, 1)
    assert home_prepared.prepare_discovery(store, 1) is not None
    queued = []

    def queue(worker, ids):
        queued.append((worker, ids))
        worker._model_active = True

    monkeypatch.setattr(RecWorker, 'trigger_artist_images', queue)
    page.goto(live_app + '/')
    page.get_by_role('tab', name='Discover', exact=True).click()
    tile = page.locator('#new-artist-grid .tile')
    tile.scroll_into_view_if_needed()
    expect(tile.locator('img')).to_have_count(0)
    assert queued
    worker, ids = queued[-1]
    client = SimpleNamespace(search=lambda name, filter: [
        {'thumbnails': [{'url': live_app + '/static/favicon.svg'}]}])
    ctx = SimpleNamespace(store=store, client_provider=lambda: {1: client})
    discover.repair_artist_images(ctx, ids, 1)
    worker._model_active = False

    expect(tile.locator('img')).to_have_count(1, timeout=10000)
    expect(tile.locator('.tile-cover')).not_to_have_class('tile-cover no-art')
    page.wait_for_function("""() => {
        const image = document.querySelector('#new-artist-grid img');
        return image && image.complete && image.naturalWidth > 0;
    }""")
    assert store.discovery.get_discovered_artists()[0]['thumbnail'].endswith('/static/favicon.svg')
