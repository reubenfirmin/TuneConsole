"""Ordinary track controls cover and center on their artwork in each surface."""
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser.test_artist_album_browser import live_artist_app  # noqa: F401
from tests.browser.test_music_search_browser import music_app, prepare_page  # noqa: F401


pytestmark = pytest.mark.browser


def assert_centered_play(cover):
    cover.hover()
    play = cover.locator('.pl-play')
    expect(play).to_have_css('opacity', '1')
    expect(cover.locator('.pl-thumb')).to_be_visible()
    geometry = cover.evaluate('''cover => {
        const play = cover.querySelector('.pl-play');
        const glyph = play.querySelector('svg') || document.createRange();
        if (glyph instanceof Range) glyph.selectNodeContents(play);
        const rect = element => {
            const {x, y, width, height} = element.getBoundingClientRect();
            return {x, y, width, height};
        };
        const box = cover.getBoundingClientRect();
        const points = [[.02,.5],[.98,.5],[.5,.02],[.5,.98],
                        [.2,.2],[.8,.2],[.2,.8],[.8,.8]];
        return {cover: rect(cover), art: rect(cover.querySelector('.pl-thumb')),
                play: rect(play), glyph: rect(glyph),
                hits: points.map(([x,y]) => play.contains(document.elementFromPoint(
                    box.x + box.width*x, box.y + box.height*y)))};
    }''')
    for axis, dimension in [('x', 'width'), ('y', 'height')]:
        for name in ('art', 'play'):
            assert geometry[name][axis] == pytest.approx(geometry['cover'][axis], abs=.5), geometry
            assert geometry[name][dimension] == pytest.approx(geometry['cover'][dimension], abs=.5), geometry
        center = geometry['cover'][axis] + geometry['cover'][dimension] / 2
        assert geometry['glyph'][axis] + geometry['glyph'][dimension] / 2 == pytest.approx(center, abs=.5), geometry
    assert all(geometry['hits']), geometry
    play.click(trial=True)
    page = cover.page
    page.mouse.move(1400, 950)
    play.focus()
    page.keyboard.press('Shift+Tab')
    page.keyboard.press('Tab')
    expect(play).to_be_focused()
    expect(play).to_have_css('opacity', '1')
    assert play.evaluate("element => element.matches(':focus-visible')")
    cover.hover()


@pytest.mark.parametrize('surface', ['album', 'artist', 'playlist'])
def test_track_table_hover_covers_artwork(live_artist_app, page, monkeypatch, pytestconfig, surface):
    app = live_artist_app
    base, store = app['base'], app['store']
    artwork = base + '/static/onboarding-albums.png'
    store.tracks.upsert_track('v1', 'SongA', 'Artist X', 'The Album', 200, 1,
                             album_browse_id='MPREb_x', thumbnail=artwork)
    client = app['clients'][app['iid']]
    get_album = client.get_album
    monkeypatch.setattr(client, 'get_album', lambda browse: {
        **get_album(browse), 'thumbnails': [{'url': artwork}]})
    playlist = store.playlists.get_playlist_for_account(app['iid'], 'PL1')
    artist = store.artists.navigation(video='v1')[0]['artist_id']
    path = {'album': '/album?browse=MPREb_x', 'artist': f'/artist?artist_id={artist}',
            'playlist': f'/playlist/{playlist.id}'}[surface]
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(base + path)
    cover = page.locator('main :is(.track-table, .artist-tracks-table) .pl-cover').first
    assert_centered_play(cover)
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / f'{surface}-play-hover.png')


def test_search_row_hover_covers_artwork(music_app, store, page, pytestconfig):
    base, _ = music_app
    store.tracks.upsert_track('local-song', 'A local favorite', 'Favorite artist',
                             thumbnail='https://example.com/cover.png')
    errors = prepare_page(page, 1440)
    page.goto(base + '/playlists')
    page.keyboard.press('Control+k')
    page.get_by_role('searchbox', name='Search music').fill('favorite')
    row = page.locator('#music-search [data-library-video="local-song"]')
    expect(row).to_be_visible()
    assert_centered_play(row.locator('.pl-cover'))
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'search-play-hover.png')
    assert not errors
