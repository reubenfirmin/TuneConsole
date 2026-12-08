"""Check that a guest radio occurrence can enter the shared player."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.web.test_taste_share import profile
from yt_playlist.library.taste_share import encode_profile
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser
PLAYER_SCRIPT = Path(__file__).parents[2] / 'src/yt_playlist/web/static/playback-controller.js'


def test_guest_radio_occurrence_starts_without_a_saved_playlist(page):
    playlist_requests = []
    continuations = []

    page.route('http://localhost/',
               lambda route: route.fulfill(content_type='text/html', body='<main></main>'))
    page.route('http://localhost/radio/status',
               lambda route: route.fulfill(json={'active': False}))

    def playlist_request(route):
        playlist_requests.append(route.request.url)
        route.fulfill(status=404)

    page.route('http://localhost/playback/playlist/**', playlist_request)

    def continue_radio(route):
        request = route.request.post_data_json
        continuations.append(request)
        next_song = {'1': ('2', 'lmnopqrstuv'), '2': ('3', 'wxyzabcdefg')}[request['occurrence']]
        occurrence, video = next_song
        route.fulfill(json={'entries': [{'source': 'youtube', 'videoId': video,
            'guestRadio': {'session': 'guest-session', 'occurrence': occurrence}}]})

    page.route('http://localhost/share/continue', continue_radio)
    page.goto('http://localhost/')
    page.add_script_tag(path=PLAYER_SCRIPT)

    result = page.evaluate('''async () => {
        const started = [];
        let complete;
        const youtube = {
            start(entry, ended) { started.push({videoId: entry.videoId, guestRadio: entry.guestRadio}); complete = ended; },
            stop() {},
        };
        const player = new window.playbackController.constructor({youtube});
        window.guestPlaybackHarness = {started, complete: () => complete()};
        try {
            await player.play([{source: 'youtube', videoId: 'abcdefghijk',
                guestRadio: {session: 'guest-session', occurrence: '1'}, occurrenceId: '1'}]);
        } catch (error) {
            return {started, error: String(error)};
        }
        return {started, error: null};
    }''')

    assert playlist_requests == []
    assert result == {'started': [{'videoId': 'abcdefghijk',
        'guestRadio': {'session': 'guest-session', 'occurrence': '1'}}], 'error': None}
    page.evaluate('() => window.guestPlaybackHarness.complete()')
    page.wait_for_function('window.guestPlaybackHarness.started.length === 2')
    page.evaluate('() => window.guestPlaybackHarness.complete()')
    page.wait_for_function('window.guestPlaybackHarness.started.length === 3')
    assert continuations == [
        {'session': 'guest-session', 'occurrence': '1'},
        {'session': 'guest-session', 'occurrence': '2'},
    ]
    assert page.evaluate('window.guestPlaybackHarness.started') == [
        {'videoId': 'abcdefghijk', 'guestRadio': {'session': 'guest-session', 'occurrence': '1'}},
        {'videoId': 'lmnopqrstuv', 'guestRadio': {'session': 'guest-session', 'occurrence': '2'}},
        {'videoId': 'wxyzabcdefg', 'guestRadio': {'session': 'guest-session', 'occurrence': '3'}},
    ]
    assert playlist_requests == []


@pytest.mark.parametrize(('route', 'field', 'value'), [
    ('/share/focus', 'interest', 'A set'),
    ('/share/vibe', 'vibe', 'relax'),
])
def test_guest_steering_keeps_the_playing_occurrence_and_refills_through_the_player(
        page, store, route, field, value):
    shared = profile()
    shared['catalog'] = [
        {'key': f'guest-{index}', 'video_id': f'{index:011d}',
         'title': f'Guest song {index}', 'artist': f'Artist {index}'}
        for index in range(20)]
    app = create_app(store, lambda: {}, now_fn=lambda: 1000, background_work=False)
    with TestClient(app, base_url='http://localhost') as http:
        assert http.post('/share/open', files={
            'file': ('friend.tctaste', encode_profile(shared))}).status_code == 200
        guest = app.state.ctx.guest_profile
        first = guest.radio_entries()[0]
        requests = []

        page.route('http://localhost/',
                   lambda intercepted: intercepted.fulfill(content_type='text/html', body='<main></main>'))
        page.route('http://localhost/radio/status',
                   lambda intercepted: intercepted.fulfill(json={'active': False}))

        def continue_radio(intercepted):
            request = intercepted.request.post_data_json
            requests.append(request)
            response = http.post('/share/continue', json=request)
            intercepted.fulfill(status=response.status_code, json=response.json())

        page.route('http://localhost/share/continue', continue_radio)
        page.goto('http://localhost/')
        page.add_script_tag(path=PLAYER_SCRIPT)
        page.evaluate('''async first => {
            const started = [];
            let complete;
            const youtube = {
                start(entry, ended) { started.push(entry); complete = ended; },
                stop() {},
            };
            const player = new window.playbackController.constructor({youtube});
            window.guestPlaybackHarness = {started, complete: () => complete()};
            await player.play([{source: 'youtube', videoId: first.video_id,
                guestRadio: first.guest_radio}]);
        }''', first)
        assert http.post(route, data={field: value}).status_code == 200
        following = guest.radio_entries()
        assert following[0]['guest_radio'] == first['guest_radio']
        page.evaluate('() => window.guestPlaybackHarness.complete()')
        page.wait_for_function('window.guestPlaybackHarness.started.length === 2')
        second = page.evaluate('window.guestPlaybackHarness.started[1]')
        assert second['videoId'] == following[1]['video_id']
        assert second['guestRadio'] == following[1]['guest_radio']
        page.evaluate('() => window.guestPlaybackHarness.complete()')
        page.wait_for_function('window.guestPlaybackHarness.started.length === 3')
        third = page.evaluate('window.guestPlaybackHarness.started[2]')
        assert third['guestRadio']['session'] == first['guest_radio']['session']
        assert requests == [first['guest_radio'], second['guestRadio']]
