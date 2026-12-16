"""Charts retain their range controls and use ordinary recording playback."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import expect

from tests.browser.test_song_actions_browser import song_app
from yt_playlist.repos import track_sources
from tests import player_event_support as player_events


def test_chart_tabs_load_once_per_range_and_preserve_navigation(song_app, page):
    store = song_app['store']
    key = store.tracks.identity_key_for_video('owned-song')
    store.history.record_history_plays(song_app['main_id'], 100, [key], source_timezone='UTC')
    requests = []
    page.on('request', lambda req: requests.append(req.url.split('?')[1]) if '/charts/panel?' in req.url else None)
    page.goto(song_app['base'] + '/charts?view=artists')
    tabs = page.locator('.chart-views')
    visible = page.locator('[data-chart-panel]:visible')
    expect(visible).to_have_attribute('data-chart-panel', 'artists')
    expect(page.locator('.chart-panel')).to_have_count(1)
    assert not requests
    tabs.get_by_text('Top songs', exact=True).click()
    expect(visible).to_have_attribute('data-chart-panel', 'songs')
    visible.locator('.song-menu-trigger').first.click()
    expect(page.locator('#song-action-menu')).to_be_visible()
    page.keyboard.press('Escape')
    tabs.get_by_text('Artists', exact=True).click()
    expect(visible).to_have_attribute('data-chart-panel', 'artists')
    tabs.get_by_text('Top songs', exact=True).click()
    expect(visible).to_have_attribute('data-chart-panel', 'songs')
    assert requests == ['view=songs&window=all']
    page.get_by_role('link', name='7d', exact=True).click()
    expect(page.locator('.chart-window a.on:visible')).to_have_text('7d')
    expect(page.locator('.chart-panel')).to_have_count(1)
    tabs.get_by_text('Artists', exact=True).click()
    expect(visible).to_have_attribute('data-chart-panel', 'artists')
    assert requests == ['view=songs&window=all', 'view=artists&window=7d']
    page.go_back()
    expect(visible).to_have_attribute('data-chart-panel', 'songs')
    page.go_forward()
    expect(visible).to_have_attribute('data-chart-panel', 'artists')
    expect(page.locator('.chart-window a.on:visible')).to_have_text('7d')


def test_failed_and_superseded_chart_clicks_keep_the_last_selection(song_app, page):
    page.goto(song_app['base'] + '/charts?view=songs')
    tabs = page.locator('.chart-views')
    visible = page.locator('[data-chart-panel]:visible')
    pattern = '**/charts/panel?view=genres*'
    page.route(pattern, lambda route: route.fulfill(status=503), times=1)
    with page.expect_response(pattern):
        tabs.get_by_text('Genres', exact=True).click()
    page.wait_for_function("Alpine.$data(document.querySelector('.chart-shell')).pending === null")
    expect(visible).to_have_attribute('data-chart-panel', 'songs')
    expect(page).to_have_url(song_app['base'] + '/charts?view=songs')
    tabs.get_by_text('Genres', exact=True).click()
    expect(visible).to_have_attribute('data-chart-panel', 'genres')
    held = []
    page.route('**/charts/panel?view=years*', lambda route: held.append(route))
    with page.expect_request('**/charts/panel?view=years*'):
        tabs.get_by_text('Years', exact=True).click()
    tabs.get_by_text('Top songs', exact=True).click()
    held[0].continue_()
    expect(visible).to_have_attribute('data-chart-panel', 'songs')
    expect(page.locator('[data-chart-panel="years"]')).to_have_count(0)


@pytest.mark.parametrize('local_only', [False, True])
def test_top_songs_copy_and_thumbnail_play(song_app, page, tmp_path, request, local_only):
    store = song_app['store']
    if local_only:
        with store.conn:
            recording = store.conn.execute(
                "INSERT INTO recordings(identity_key,title,artist,created_at) VALUES (?,?,?,?)",
                ('@local-recording:chart', 'Owned Song', 'Artist & Friends', 1)).lastrowid
            source = track_sources.create(store.conn, recording, None, None, 'Owned Song', 'Artist & Friends',
                local={'local_id': 'local-chart', 'local_root': str(tmp_path),
                       'local_path': str(tmp_path / 'chart.wav'),
                       'local_file': {'revision': [1, 2, 3, 4], 'details': {}}, 'local_present': 1})
            track_sources.save_to_library(store.conn, [source], 1)
            store.conn.execute('UPDATE track_sources SET available=1,thumbnail=? WHERE id=?',
                               ('/static/road-trip-hero.webp', source))
            from yt_playlist.repos import source_metadata
            source_metadata.refresh_entries(store.conn, (source,))
        key = '@local-recording:chart'
    else:
        source = store.tracks.upsert_track('owned-song', 'Owned Song', 'Artist & Friends', 'Album', 180,
                                          thumbnail='/static/road-trip-hero.webp')
        track = store.tracks.catalog_subject(source)
        recording, key = track['recording_id'], track['identity_key']
    store.history.record_history_plays(song_app['main_id'], 100, [key], source_timezone='UTC')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.route('**/api/music/play', lambda route: route.fulfill(json={'status': 'playing'}))
    page.goto(song_app['base'] + '/charts?view=songs')
    expect(page.get_by_text('Ranked by days heard.', exact=False)).not_to_be_visible()
    expect(page.get_by_text('History', exact=True)).not_to_be_visible()
    expect(page.get_by_role('button', name='How to read', exact=True)).not_to_be_visible()
    expect(page.get_by_role('link', name='All time', exact=True)).to_be_visible()
    panel = page.locator('.chart-panel').filter(has=page.get_by_role('columnheader', name='Song', exact=True))
    expect(panel.get_by_role('columnheader', name='Listening days', exact=True)).to_be_visible()
    play = panel.get_by_role('button', name='Play Owned Song', exact=True)
    page.get_by_role('heading', name='Charts', exact=True).hover()
    expect(play).not_to_be_focused()
    expect(play).to_have_css('opacity', '0')
    page.screenshot(path=Path(request.config.getoption('output')) / f'chart-songs-idle-{local_only}.png')
    play.locator('..').hover()
    expect(play).to_have_css('opacity', '1')
    expect(play.locator('svg')).to_be_visible()
    page.screenshot(path=Path(request.config.getoption('output')) / f'chart-songs-hover-{local_only}.png')
    with page.expect_request(lambda r: r.url.endswith('/api/music/play') and r.method == 'POST') as started:
        play.click()
    assert started.value.post_data_json == {'kind': 'track', 'id': recording}
    page.get_by_role('heading', name='Charts', exact=True).hover()
    # Clicking leaves the button focused, so moving the pointer cannot hide it.
    expect(play).to_be_focused()
    expect(play).to_have_css('opacity', '1')
    play.press('Shift+Tab')
    expect(play).not_to_be_focused()
    expect(play).to_have_css('opacity', '0')
    page.keyboard.press('Tab')
    expect(play).to_be_focused()
    expect(play).to_have_css('opacity', '1')
    page.screenshot(path=Path(request.config.getoption('output')) / f'chart-songs-{local_only}.png')
    # Client-side tabs keep the same URL range behavior and unaffected help.
    page.get_by_role('button', name='Genres', exact=True).click()
    expect(page.get_by_text('History', exact=True)).not_to_be_visible()
    expect(page.get_by_role('button', name='How to read', exact=True)).not_to_be_visible()
    page.get_by_role('button', name='Top songs', exact=True).click()
    expect(page.get_by_text('History', exact=True)).not_to_be_visible()
    assert page.get_by_role('link', name='30d', exact=True).get_attribute('href').endswith('view=songs')


def test_artist_chart_removes_copy_and_percentage_column(song_app, page, request):
    store = song_app['store']
    key = store.tracks.identity_key_for_video('owned-song')
    # This shared app's clock is 100: seed a completed day before that instant.
    store.history.record_history_plays(song_app['main_id'], -86400, [key], source_timezone='UTC')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(song_app['base'] + '/charts?view=artists')
    expect(page.get_by_text('Ranked by days heard.', exact=False)).not_to_be_visible()
    expect(page.get_by_text('History', exact=True)).not_to_be_visible()
    expect(page.get_by_role('button', name='How to read', exact=True)).not_to_be_visible()
    table = page.locator('table[data-dimension="artist"]')
    expect(table.locator('thead th')).to_have_text(['#', '', 'Artist', 'share of listening days', 'vs library'])
    expect(table.locator('tbody tr')).to_have_count(1)
    expect(table.locator('tbody tr td')).to_have_count(5)
    expect(table.get_by_role('link', name='Artist & Friends', exact=True)).to_be_visible()
    assert all(not cell.inner_text().endswith('%') for cell in table.locator('tbody tr td').all())
    page.screenshot(path=Path(request.config.getoption('output')) / 'chart-artists.png')
    page.get_by_role('link', name='7d', exact=True).click()
    expect(page).to_have_url(song_app['base'] + '/charts?window=7d&view=artists')
    expect(page.get_by_text('History', exact=True)).not_to_be_visible()


def test_genre_ticker_tracks_period_extremes_and_opening_share(song_app, page, request):
    store = song_app['store']
    for genre, days in [('House', (1, 2, 3, 9)), ('Jazz', (1, 8, 9, 10))]:
        video = f'ticker-{genre}'
        track = store.tracks.upsert_track(video, genre, f'{genre} artist', '', 180)
        store.tracks.set_track_genre(track, genre)
        key = store.tracks.identity_key_for_video(video)
        for day in days:
            store.history.record_history_plays(song_app['main_id'], -86400 * day, [key], source_timezone='UTC')

    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(song_app['base'] + '/charts?view=genres')
    candles = page.locator('.ticker-candle.dim-genre')
    expect(candles).to_have_count(2)
    expect(candles.locator('.tk-open, .tk-whisker')).to_have_count(0)
    page.get_by_role('link', name='7d', exact=True).click()
    expect(candles.locator('.tk-open')).to_have_count(2)
    expect(candles.locator('.tk-whisker')).to_have_count(2)
    for i, (start, end) in enumerate([(33.33, 100), (100, 33.33)]):
        bar = candles.nth(i)
        assert bar.locator('.tk-open').evaluate('el => parseFloat(el.style.left)') == start
        assert bar.locator('.tk-bar').evaluate('el => parseFloat(el.style.width)') == end
        assert bar.locator('.tk-whisker').evaluate(
            'el => [parseFloat(el.style.left), parseFloat(el.style.width)]') == [33.33, 66.67]
    # The tooltip anchors to the row at focus time, after the page entrance.
    candles.first.evaluate("""async el => {
        await document.fonts.ready
        await Promise.all(document.getAnimations().filter(a => a.animationName === 'rise').map(a => a.finished))
    }""")
    candles.first.focus()
    tip = page.locator('.viz-tip.on')
    expect(tip).to_contain_text('House')
    expect(tip).to_contain_text('25.0% to 75.0%')
    expect(tip).to_contain_text('50.0% to 75.0%')
    page.screenshot(path=Path(request.config.getoption('output')) / 'changing-genres.png', animations='disabled')


def test_genre_chart_removes_marked_copy_and_percentage_column(song_app, page, request):
    store = song_app['store']
    source = store.tracks.upsert_track('genre-song', 'Genre song', 'Genre artist', '', 180)
    store.tracks.set_track_genre(source, 'House')
    key = store.tracks.identity_key_for_video('genre-song')
    store.history.record_history_plays(song_app['main_id'], -86400, [key], source_timezone='UTC')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(song_app['base'] + '/charts?view=genres')
    expect(page.get_by_text('Ranked by days heard.', exact=False)).not_to_be_visible()
    expect(page.get_by_text('History', exact=True)).not_to_be_visible()
    expect(page.get_by_role('button', name='How to read', exact=True)).not_to_be_visible()
    table = page.locator('table[data-dimension="genre"]')
    expect(table.locator('thead th')).to_have_text(['#', 'Sub-genre', 'share of listening days', 'vs library'])
    expect(table.locator('tbody tr')).to_have_count(1)
    expect(table.locator('tbody tr td')).to_have_count(4)
    assert all(not cell.inner_text().endswith('%') for cell in table.locator('tbody tr td').all())
    page.screenshot(path=Path(request.config.getoption('output')) / 'chart-genres.png')


def test_year_chart_removes_marked_copy_and_percentage_column(song_app, page, request):
    store = song_app['store']
    source = store.tracks.upsert_track('year-song', 'Year song', 'Year artist', '', 180)
    store.tracks.set_track_year(source, '1994')
    key = store.tracks.identity_key_for_video('year-song')
    store.history.record_history_plays(song_app['main_id'], -86400, [key], source_timezone='UTC')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(song_app['base'] + '/charts?view=years')
    expect(page.get_by_text('Ranked by days heard.', exact=False)).not_to_be_visible()
    expect(page.get_by_text('History', exact=True)).not_to_be_visible()
    expect(page.get_by_role('button', name='How to read', exact=True)).not_to_be_visible()
    table = page.locator('table[data-dimension="year"]')
    expect(table.locator('thead th')).to_have_text(['#', 'Decade', 'share of listening days', 'vs library'])
    expect(table.locator('tbody tr')).to_have_count(1)
    expect(table.locator('tbody tr td')).to_have_count(4)
    expect(table.locator('tbody tr .tklabel')).to_have_text('1990s')
    assert all(not cell.inner_text().endswith('%') for cell in table.locator('tbody tr td').all())
    page.screenshot(path=Path(request.config.getoption('output')) / 'chart-years.png')


def test_album_chart_thumbnail_play_and_simplified_columns(song_app, page, request, monkeypatch):
    from tests.browser.test_album_listening_browser import _player

    store = song_app['store']
    source = store.tracks.upsert_track(
        'album-song', 'Album song', 'Album artist', 'Chart Album', 180,
        thumbnail='/static/road-trip-hero.webp', album_browse_id='MPREb_chart_album')
    key = store.tracks.identity_key_for_video('album-song')
    album_id = store.conn.execute(
        "SELECT album_id FROM album_provider_ids WHERE provider='youtube' AND provider_id=?",
        ('MPREb_chart_album',)).fetchone()['album_id']
    song_app['main']._albums['MPREb_chart_album'] = {
        'title': 'Chart Album', 'artists': [{'name': 'Album artist'}],
        'thumbnails': [{'url': '/static/road-trip-hero.webp'}],
        'tracks': [{'videoId': 'album-song', 'title': 'Album song', 'duration': '3:00',
                    'artists': [{'name': 'Album artist'}]}]}
    bridge = song_app['app'].state.ctx.bridge
    bridge.connect(lambda message: None, None)
    sent = []
    monkeypatch.setattr(bridge, '_queue_control', sent.append)
    player_app = SimpleNamespace(bridge=bridge, sent=sent, store=store, active=True)
    status = _player(page, player_app)
    status['now_playing'].update(video_id='album-song', title='Album song', artist='Album artist',
        album_browse_id='MPREb_chart_album', playlist_ytm_id=None, paused=True, duration=180, position=0.5,
        thumbnail='/static/road-trip-hero.webp',
        source={'kind': 'album', 'url': '/album?browse=MPREb_chart_album', 'title': 'Chart Album'})
    store.history.record_history_plays(song_app['main_id'], -86400, [key], source_timezone='UTC')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    try:
        page.goto(song_app['base'] + '/charts?view=albums')
        expect(page.get_by_text('Ranked by days heard.', exact=False)).not_to_be_visible()
        expect(page.get_by_text('History', exact=True)).not_to_be_visible()
        expect(page.get_by_role('button', name='How to read', exact=True)).not_to_be_visible()
        table = page.locator('table[data-dimension="album"]')
        expect(table.locator('thead th')).to_have_text(['#', '', 'Album', 'share of listening days'])
        expect(table.locator('tbody tr')).to_have_count(1)
        expect(table.locator('tbody tr td')).to_have_count(4)
        assert all(not cell.inner_text().endswith('%') for cell in table.locator('tbody tr td').all())
        expect(table.get_by_role('link', name='Chart Album')).to_be_visible()
        art = table.locator('.chart-art')
        play = art.get_by_role('button', name='Play Chart Album')
        expect(art.locator('img')).to_be_visible()
        expect(play).to_have_css('opacity', '0')
        table.locator('.tklabel').hover()
        expect(play).to_have_css('opacity', '0')
        art.hover()
        expect(play).to_have_css('opacity', '1')
        page.screenshot(path=Path(request.config.getoption('output')) / 'chart-albums-hover.png')
        with page.expect_request(lambda req: req.url.endswith('/api/music/play') and req.method == 'POST') as started, \
                page.expect_response('**/api/music/play') as response:
            play.click()
            page.wait_for_function('window.playbackController.state()?.starting === true')
            status['now_playing']['paused'] = False
        assert started.value.post_data_json == {'kind': 'album', 'id': album_id}
        assert response.value.json()['status'] in {'playing', 'dispatched'}, response.value.json()
        assert len(sent) == 1 and sent[0]['url'] == 'https://music.youtube.com/watch?v=album-song'
        assert sent[0]['playbackId']
        player_app.push()
        page.wait_for_function('''albumId => {
            const state = window.playbackController.state();
            return state?.entry.albumId === albumId && state.entry.videoId === 'album-song'
                && !state.starting && !state.paused;
        }''', arg=album_id)
        artwork = page.get_by_role('dialog', name='Chart Album', exact=True)
        expect(artwork).to_be_visible()
        expect(artwork.get_by_role('button', name='Pause', exact=True)).to_be_visible()
        page.screenshot(path=Path(request.config.getoption('output')) / 'chart-albums-playing.png')
        expect(page).to_have_url(song_app['base'] + '/charts?view=albums')
    finally:
        player_app.active = False


def test_playlist_chart_counts_own_playback_and_hides_marked_copy(song_app, page, request):
    store = song_app['store']
    source = song_app['source']
    key = store.tracks.identity_key_for_video('owned-song')
    store.history.record_history_plays(song_app['main_id'], 50, [key], source_timezone='UTC')
    assert player_events.persist_player_event(SimpleNamespace(store=store), {
        'kind': 'state', 'state': 'playing', 'videoId': 'owned-song',
        'playlist': 'OLAKalbum', 'position': 12}, 60, song_app['main_id'])
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(song_app['base'] + '/charts?view=playlists')
    expect(page.get_by_text('Ranked by days heard.', exact=False)).not_to_be_visible()
    expect(page.get_by_text('History', exact=True)).not_to_be_visible()
    expect(page.get_by_role('button', name='How to read', exact=True)).not_to_be_visible()
    expect(page.locator('table[data-dimension="playlist"]')).to_have_count(0)
    expect(page.get_by_text('No playlist plays yet.')).to_be_visible()
    assert player_events.persist_player_event(SimpleNamespace(store=store), {
        'kind': 'state', 'state': 'playing', 'videoId': 'owned-song',
        'playlist': 'SOURCE', 'position': 12}, 80, song_app['main_id'])
    page.reload()
    table = page.locator('table[data-dimension="playlist"]')
    expect(table.locator('thead th')).to_have_text(
        ['#', '', 'Playlist', 'share of playlist plays'])
    expect(table.locator('tbody tr')).to_have_count(1)
    expect(table.locator('tbody tr td')).to_have_count(4)
    expect(table.get_by_role('link', name='Source mix')).to_have_attribute('href', f'/playlist/{source}')
    assert all(not cell.inner_text().endswith('%') for cell in table.locator('tbody tr td').all())
    page.screenshot(path=Path(request.config.getoption('output')) / 'chart-playlists.png')
