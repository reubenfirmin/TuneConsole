"""Independent review case for storage-neutral album chart playback."""

from pathlib import Path

from playwright.sync_api import expect

from tests.browser.test_song_actions_browser import song_app
from tests.browser.quiet_action_support import action_evidence
from tests.test_local_source_storage import snapshot


def test_local_only_album_chart_keeps_artwork_label_and_play_control(song_app, page, tmp_path, request, action_evidence):
    store = song_app['store']
    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    local_album = store.conn.execute(
        "SELECT a.id FROM albums a JOIN album_provider_ids p ON p.album_id=a.id "
        "WHERE p.provider='local' LIMIT 1").fetchone()
    assert local_album is not None
    store.conn.execute(
        'UPDATE albums SET thumbnail=? WHERE id=?',
        ('/static/road-trip-hero.webp', local_album['id']))
    store.conn.commit()
    source = store.tracks.local_sources.local_playback_sources()[0]
    assert store.conn.execute(
        'SELECT 1 FROM album_tracks WHERE album_id=? AND entry_id=?',
        (local_album['id'], source['id'])).fetchone() is not None
    store.history.record_history_plays(
        song_app['main_id'], -86400, [source['identity_key']], source_timezone='UTC')
    assert store.conn.execute(
        'SELECT 1 FROM listening_days WHERE identity_key=?',
        (source['identity_key'],)).fetchone() is not None

    page.goto(song_app['base'] + '/charts?view=albums')
    row = page.locator('table[data-dimension="album"] tbody tr').first
    expect(row).to_be_visible()
    expect(row.get_by_text('Album', exact=True)).to_be_visible()
    expect(row.locator('.chart-art img')).to_be_visible()
    row.locator('.chart-art').hover()
    play = row.get_by_role('button', name='Play Album')
    expect(play).to_be_visible()
    expect(play).to_have_css('opacity', '1')
    page.evaluate('document.fonts.ready')
    expect(page.locator('main')).to_have_css('opacity', '1')
    page.screenshot(path=Path(request.config.getoption('output')) / 'local-album-chart.png', full_page=True)
    with page.expect_request(lambda req: req.url.endswith('/api/music/play') and req.method == 'POST') as started, \
            page.expect_response('**/api/music/play') as response:
        play.click()
    assert started.value.post_data_json == {'kind': 'album', 'id': local_album['id']}
    assert response.value.json()['status'] == 'playing'
    page.wait_for_function('''() => [...document.querySelectorAll('audio')].some(
        audio => !audio.paused && audio.currentTime > 0 && audio.currentSrc.includes('/local-audio/'))''')
    state = page.evaluate('window.playbackController.state()')
    assert state['entry']['source'] == 'local' and state['entry']['albumId'] == local_album['id']
    assert not song_app['app'].state.ctx.bridge.connected
    dialog = page.get_by_role('dialog', name='Album', exact=True)
    expect(dialog).to_be_visible()
    expect(dialog.locator('.album-listening-cover')).to_have_attribute('src', '/static/road-trip-hero.webp')
    page.screenshot(path=Path(request.config.getoption('output')) / 'local-album-playing.png', full_page=True)
