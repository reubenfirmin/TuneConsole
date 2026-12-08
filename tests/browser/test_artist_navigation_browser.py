"""Follow two identical artist labels without switching their identities."""
import pytest
from playwright.sync_api import expect

from tests.web.test_artist_navigation import seed_artists
from yt_playlist.util.navigation import track_url

pytestmark = pytest.mark.browser


def test_homonymous_album_and_playlist_links_open_their_own_artist(live_app, store, page, monkeypatch):
    _, playlist, (matador, other) = seed_artists(store)
    monkeypatch.setattr('yt_playlist.composition.analytics_composition.fetch_artist_info',
        lambda ctx, name, browse: {'name': name, 'browse_id': browse, 'albums': [],
                                  'bio': 'Biography for ' + browse})
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/album?browse=B_matador')
    song = {'video_id': 'video/a+b', 'title': "A & B's ~ (!*) café", 'artist_browse_id': 'UC_matador'}
    assert page.evaluate('song => trackUrl(song)', song) == track_url(song)
    artist = page.locator('.album-artist')
    expect(artist).to_have_attribute('href', f'/artist?artist_id={matador}')
    artist.click()
    expect(page).to_have_url(live_app + f'/artist?artist_id={matador}')
    expect(page.get_by_role('heading', name='Matador', exact=True)).to_be_visible()
    expect(page.locator('#app-page')).to_contain_text('Biography for UC_matador')
    expect(page.get_by_role('link', name='Kingswing', exact=True)).to_be_visible()
    expect(page.get_by_role('link', name='Other song', exact=True)).to_have_count(0)
    page.screenshot(path='build/test-reports/1245-matador-desktop.png', full_page=True)
    page.goto(live_app + f'/playlist/{playlist}')
    row = page.locator('tr[data-vid="other"]')
    expect(row.get_by_role('link', name='Matador', exact=True)).to_have_attribute('href', f'/artist?artist_id={other}')
    row.get_by_role('link', name='Matador', exact=True).click()
    expect(page).to_have_url(live_app + f'/artist?artist_id={other}')
    expect(page.locator('#app-page')).to_contain_text('Biography for UC_other')
    expect(page.get_by_role('link', name='Other song', exact=True)).to_be_visible()
    expect(page.get_by_role('link', name='Kingswing', exact=True)).to_have_count(0)
    assert not errors


def test_library_table_sorting_and_links_survive_navigation(live_app, store, page, monkeypatch):
    _, _, (matador, other) = seed_artists(store)
    monkeypatch.setattr('yt_playlist.composition.analytics_composition.fetch_artist_info',
        lambda ctx, name, browse: {'name': name, 'browse_id': browse, 'albums': [],
                                  'bio': 'Biography for ' + browse})
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/albums')
    expect(page.locator('.global-now-playing')).to_have_count(1)
    page.evaluate('window.originalPlayer = document.querySelector(".global-now-playing")')
    rows = page.locator('.album-index tbody tr')
    heading = page.get_by_role('button', name='Album', exact=True)
    heading.click()
    expect(rows.locator('a.ptitle')).to_have_text(['Other release', 'Velvet Revolver'])
    expect(heading.locator('.sort-indicator')).to_have_class('sort-indicator is-ascending')
    assert heading.get_attribute('@keydown.enter.prevent') == "sortBy('album')"
    heading.press('Enter')
    expect(rows.locator('a.ptitle')).to_have_text(['Velvet Revolver', 'Other release'])
    heading.press('Space')
    expect(rows.locator('a.ptitle')).to_have_text(['Other release', 'Velvet Revolver'])
    heading.click()
    expect(rows.locator('a.ptitle')).to_have_text(['Velvet Revolver', 'Other release'])
    first = rows.first.get_by_role('link', name='Matador', exact=True)
    expect(first).to_have_attribute('href', f'/artist?artist_id={matador}')
    first.click()
    expect(page.locator('#app-page')).to_contain_text('Biography for UC_matador')
    page.go_back()
    expect(page.locator('main h1')).to_have_text('Albums')
    page.evaluate('''() => {
        window.tornDownCells = 0;
        window.processedCells = 0;
        document.addEventListener('htmx:beforeCleanupElement', event => {
            if (event.target.tagName === 'TD') window.tornDownCells++;
        });
        document.addEventListener('htmx:afterProcessNode', event => {
            if (event.target.tagName === 'TD') window.processedCells++;
        });
    }''')
    page.get_by_role('navigation', name='Main navigation').get_by_role('link', name='Artists', exact=True).click()
    expect(page.locator('main h1')).to_have_text('Artists')
    # Static index rows hold no controls of their own, so neither teardown nor
    # incoming swap visits every cell.
    assert page.evaluate('window.tornDownCells') == 0
    assert page.evaluate('window.processedCells') == 0
    page.get_by_role('button', name='Songs', exact=True).click()
    expect(page.locator('tbody a.ptitle')).to_have_count(2)
    artist = page.locator(f'tbody a[href="/artist?artist_id={other}"]')
    artist.click()
    expect(page.locator('#app-page')).to_contain_text('Biography for UC_other')
    assert page.evaluate('window.originalPlayer === document.querySelector(".global-now-playing")')
    assert not errors
