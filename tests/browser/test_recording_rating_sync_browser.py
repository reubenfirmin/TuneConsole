"""Visible storage copies and the persistent player share existing rating controls."""
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser.test_song_actions_browser import song_app  # noqa: F401
from tests.web.test_recording_ratings import identified_local, associate


@pytest.mark.parametrize('storage', ['youtube', 'local'])
def test_recording_copies_and_now_playing_share_hearts_and_skulls(song_app, page, tmp_path, request, storage):
    store = song_app['store']
    recording = identified_local(store, tmp_path)
    for video in ('owned-song', 'another-upload'):
        associate(store, video, recording)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(f"{song_app['base']}/track/recording/{recording}")
    # Controlled paused playback context starts no audio. Stop status refreshes
    # to establish that clicks synchronize every copy without rating polling.
    page.evaluate('''({recording, storage}) => {
        window.playbackStatus.stop();
        window.playbackStatus.refresh = () => Promise.resolve();
        const player = Alpine.$data(document.querySelector('.global-now-playing'));
        if (storage === 'local') {
            player.applyQueue({entry:{recordingId:recording, mediaUrl:'/local-audio/local-song',
                title:'Song', artist:'Artist'}, paused:true});
        } else {
            player.apply({connected:true, ratingVersion:window.tcRatings.version(), now_playing:{
                recording_id:recording, video_id:'another-upload', title:'Song', artist:'Artist',
                paused:true, likeStatus:'INDIFFERENT'}});
        }
    }''', {'recording': recording, 'storage': storage})
    copies = page.locator('#track-variants .like-btn')
    expect(copies).to_have_count(3)
    player_heart = page.locator('.global-now-playing .hs-heart')
    player_skull = page.locator('.global-now-playing .hs-skull')
    expect(player_heart).to_be_visible()

    def check(status):
        for heart in [page.locator('.track-heart'), player_heart, *copies.all()]:
            expect(heart).to_have_attribute('aria-pressed', str(status == 'LIKE').lower())
        for skull in (page.locator('.track-skull'), player_skull):
            expect(skull).to_have_attribute('aria-pressed', str(status == 'DISLIKE').lower())
        assert page.evaluate('''() => [...document.querySelectorAll('#track-variants td.liked-col')]
            .map(node => Alpine.$data(node).status)''') == [status] * 3

    for control, status in ((copies.first, 'LIKE'), (page.locator('.track-skull'), 'DISLIKE'),
                            (player_heart, 'LIKE')):
        with page.expect_response(lambda response: response.request.method == 'POST'
                                  and response.url.endswith('/rating')) as response:
            control.click()
        assert response.value.json()['status'] == status
        check(status)
        assert store.tracks.recording_rating_status(recording) == status
        if storage == 'local':
            page.evaluate('''() => {
                const player = Alpine.$data(document.querySelector('.global-now-playing'));
                player.applyQueue({entry:{...player.mixedEntry}, paused:true});
            }''')
            check(status)
    page.screenshot(path=Path(request.config.getoption('output')) / f'shared-recording-rating-{storage}.png',
                    full_page=True)
    assert not errors, errors
