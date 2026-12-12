"""Function-scoped Radio browser API fixture with strict request assertions."""
from contextlib import contextmanager
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.templating import Jinja2Templates
from playwright.sync_api import expect

from tests.home_fixture_support import returning_listener


@contextmanager
def _radio_ui_session(home_pages_only, live_app, store, page, *, open_radio=True):
    store.settings.set_setting("last_sync_at", "1")
    # The Store fixture privately restores the genuine prepared mix before the
    # live app starts. All routing, remote state and browser context stay local.
    tracks = [{"key": f"night frequency {i + 1}|artist {i + 1}",
               "recording_id": i + 1,
               "video_id": f"radio{i}", "title": f"Night frequency {i + 1}",
               "artist": f"Artist {i + 1}", "thumbnail": f"{live_app}/radio-art/{i}.svg",
               "artist_links": [{'name': f'Artist {i + 1}', 'href': f'/artist?artist_id={i + 1}'}]}
              for i in range(16)]
    # This fixture offers an already prepared Radio menu. Match the observed
    # readiness used by native Home navigation, as well as the mocked API.
    with store.conn:
        store.conn.execute("UPDATE recordings SET enrichment_run_history='[[\"fixture\",1,0]]'")
    store.settings.set_setting('radio_seed_offer', json.dumps({'tracks': tracks, 'menu_id': 'seeds'}))
    # This is a returning listener's unlocked launcher. Prepared output alone
    # does not establish that a fresh account has reached Radio on the journey.
    returning_listener(store, 'radio', 'mixes')
    page.add_init_script('''localStorage.setItem('tc-growth-notices-v1', JSON.stringify({
      seen: ['listening', 'radio', 'vibes'], later: true,
    }))''')
    live_sockets = {}

    def frame(topic):
        state = api.state if topic == 'radio' else {
            "connected": True, "now_playing": {**api.playing, 'snapshot_age': 0} if api.playing else None,
            "radio_episode": api.state.get("episode_id") if api.state.get("active") else None}
        return json.dumps({'type': topic, 'state': state})

    def push_live(topic):
        payload = frame(topic)
        for ws, radio_on in list(live_sockets.items()):
            if topic == 'radio' and (not radio_on or api.hold_radio):
                continue
            try:
                ws.send(payload)
            except Exception:
                live_sockets.pop(ws, None)

    class _RadioApi(SimpleNamespace):
        def __setattr__(self, name, value):
            super().__setattr__(name, value)
            if name == 'state' and getattr(self, '_live_push', False):
                push_live('radio')
            if name == 'playing' and getattr(self, '_live_push', False):
                push_live('playback')

    api = _RadioApi(state={"active": False}, starts=[], seeds=[], plays=[], playlists=[], stops=[],
                    launches={}, launch_reads=[], controls=[],
                    hold_seed=False, hold_playlist=False, hold_radio=False, playing=None, errors=[], tracks=tracks,
                    _live_push=False)
    api.push_live = push_live
    api.disconnect = lambda: [ws.close(code=1001, reason='Disconnected') for ws in list(live_sockets)]

    def live_ws(ws):
        live_sockets[ws] = False
        ws.send(frame('playback'))

        def on_msg(data):
            try:
                msg = json.loads(data)
            except (TypeError, ValueError):
                return
            if msg.get('type') == 'subscribe' and 'radio' in msg:
                live_sockets[ws] = bool(msg.get('radio'))
                if live_sockets.get(ws) and not api.hold_radio:
                    ws.send(frame('radio'))

        ws.on_message(on_msg)
        ws.on_close(lambda code, reason: live_sockets.pop(ws, None))

    def entry(track):
        return {'source': 'youtube', 'videoId': track['video_id'],
                'recordingId': track['recording_id'], 'recordingKey': track['key'],
                'title': track['title'], 'artist': track['artist'], 'thumbnail': track['thumbnail']}

    api.entry = entry
    api.ready = {"active": True, "starting": False, "can_play_songs": True, "app_owned": True,
                 "episode_id": "test-radio-episode", "playlist_id": "PLRADIO", "local_id": 1,
                 "tracks": tracks[:3], "history_count": 1, "position": 0, "title": "Radio Session",
                 "entries": [{**entry(tracks[0]), 'playlistId': 1, 'occurrenceId': 1,
                              'radio': {'episode_id': 'test-radio-episode'}}],
                 "directions": [{"slot": i, "id": f"direction{i}", "active": i == 0,
                                 "label": ["Stay here", "Deeper", "Brighter", "Further"][i],
                                 "tracks": tracks[i + 1:i + 4]} for i in range(4)]}
    templates = Jinja2Templates(directory='src/yt_playlist/web/templates')
    options = templates.get_template('_partials/radio_options.html').render()
    api.playlist = ('<div class="radio-track-scroll"><table class="track-table"><thead><tr><th>Song</th><th>' + options +
                    '</th></tr></thead><tbody><tr data-vid="radio0" data-recording-key="' + tracks[0]['key'] +
                    '"><td>Night frequency 1</td></tr></tbody></table></div>')

    def observe(track):
        # The ordinary player publishes the selected recording after observing
        # its audio. Artwork consumes that event for both local and cloud audio.
        queue_entry = {'source': 'youtube', 'videoId': track['video_id'],
                       'recordingId': track['recording_id'], 'recordingKey': track['key'],
                       'title': track['title'], 'artist': track['artist'],
                       'thumbnail': track['thumbnail'],
                       'radio': {'episode_id': api.state['episode_id']}}
        api.playing = {'video_id': track['video_id'], 'title': track['title'],
                       'artist': track['artist'], 'thumbnail': track['thumbnail'],
                       'paused': False, 'output_ready': True, 'queue_entry': queue_entry}
        page.evaluate('''entry => {
            window.dispatchEvent(new CustomEvent('playback-state', {
                detail: {entry, paused: false, starting: false, index: 0, length: 1}
            }));
        }''', queue_entry)

    api.observe = observe

    def playlist(route):
        if api.hold_playlist:
            api.playlists.append(route)
        else:
            route.fulfill(content_type="text/html", body=api.playlist)

    def stop(route):
        api.stops.append(route.request.method)
        api.state = {"active": False}
        route.fulfill(json={"ok": True, **api.state})

    def seed(route):
        api.seeds.append(route)
        if not api.hold_seed:
            track = next(track for track in tracks if track['key'] == route.request.post_data_json['recording_key'])
            route.fulfill(json={'ok': True, 'entry': entry(track)})

    def play(route):
        request = route.request.post_data_json
        api.plays.append(request)
        token = request.get('playbackId') or f'fixture-playback-{len(api.plays)}'
        vid = parse_qs(urlsplit(request['url']).query)['v'][0]
        if getattr(api, 'silent_player', False):
            route.fulfill(json={'ok': True, 'playback_id': token})
            return
        track = next((t for t in tracks if t['video_id'] == vid), None)
        queue_entry = ({**entry(track), 'radio': {'episode_id': api.state['episode_id']}}
                       if track and api.state.get('episode_id') else None)
        api.playing = {'video_id': vid, 'playback_id': token, 'paused': False, 'output_ready': True,
                       **({'title': track['title'], 'artist': track['artist'], 'thumbnail': track['thumbnail'],
                           'queue_entry': queue_entry} if track else {})}
        route.fulfill(json={'ok': True, 'playback_id': token})

    def takeover(route):
        if api.playing:
            api.playing = {**api.playing, 'paused': True}
        route.fulfill(json={'ok': True})

    def control(route):
        params = parse_qs(urlsplit(route.request.url).query)
        assert params['action'][0] in ('pause', 'play')
        assert params['videoId'][0]
        api.controls.append(params)
        if api.playing and params['videoId'][0] == api.playing['video_id']:
            api.playing = {**api.playing, 'paused': params['action'][0] == 'pause'}
        # Ordinary controls receive a dispatch receipt, without any extension
        # acknowledgement or completion observation.
        route.fulfill(json={'ok': True})

    def launch(route):
        identity = urlsplit(route.request.url).path.rsplit('/', 1)[-1]
        api.launch_reads.append(identity)
        route.fulfill(json=api.launches.get(identity,
            {'launch_id': identity, 'pending': True, 'ok': False}))

    def art(route):
        index = int(route.request.url.rsplit("/", 1)[1].split(".")[0])
        hue = index * 29
        route.fulfill(content_type="image/svg+xml", body=f'''<svg xmlns="http://www.w3.org/2000/svg" width="300" height="300" viewBox="0 0 300 300">
          <defs><linearGradient id="g" x2="1" y2="1"><stop stop-color="hsl({hue} 50% 25%)"/><stop offset="1" stop-color="hsl({hue + 70} 60% 55%)"/></linearGradient></defs>
          <path fill="url(#g)" d="M0 0h300v300H0z"/><circle cx="150" cy="150" r="95" fill="none" stroke="white" stroke-opacity=".25" stroke-width="28"/>
          <circle cx="150" cy="150" r="22" fill="white" fill-opacity=".65"/></svg>''')

    page.on("pageerror", lambda error: api.errors.append(str(error)))
    page.route_web_socket("**/live/ws", live_ws)
    page.route("**/radio-art/*.svg", art)
    page.route("**/radio/seeds", lambda route: route.fulfill(json={"tracks": tracks, "menu_id": "seeds"}))
    page.route("**/radio/seed", seed)
    page.route("**/radio/start", lambda route: api.starts.append(route))
    page.route('**/radio/launch/*', launch)
    page.route("**/radio/playlist", playlist)
    page.route("**/radio/stop", stop)
    page.route("**/radio/seen", lambda route: route.fulfill(json={"ok": True}))
    # UI tests retain the real shared controller and its source handoff/dispatch
    # ordering. Only the extension transport is controlled here; real local and
    # installed-extension media are exercised in the playback browser tests.
    page.route("**/play", play)
    page.route('**/now-playing/toggle?*', control)
    page.route("**/home/tv/takeover", takeover)
    page.set_viewport_size({"width": 1440, "height": 1000})
    if open_radio:
        page.goto(f"{live_app}/#radio")
        expect(page.locator(".radio-seed")).to_have_count(16)
    api._live_push = True
    yield api
    assert not api.errors, api.errors


@pytest.fixture
def radio_ui_routes(home_pages_only, live_app, store, page):
    with _radio_ui_session(home_pages_only, live_app, store, page, open_radio=False) as api:
        yield api


@pytest.fixture
def radio_ui(home_pages_only, live_app, store, page):
    with _radio_ui_session(home_pages_only, live_app, store, page, open_radio=True) as api:
        yield api
