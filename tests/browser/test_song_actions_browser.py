"""The same song menu works across views; playlist writes and modal focus stay predictable."""
import socket
import threading
from time import time
from tests.enrichment_support import seed_enrichment

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.conftest import _track
from tests.test_song_actions import seed_song_actions
from tests.test_playlist_mirroring import MirrorClient, settle_mirror
from tests.live_server import LiveServer
from tests.metadata_provenance_support import provider_result
from tests.browser.quiet_action_support import action_evidence, assert_quiet_action


@pytest.fixture
def song_app(file_backed_store):
    # Exercise production's independent SQLite readers. An in-memory request
    # copies the database once and cannot observe a concurrent SQL projection.
    store = file_backed_store
    data = seed_song_actions(store)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(data["app"], host="127.0.0.1", port=port, log_level="warning"))
    with LiveServer(server):
        yield {**data, "base": f"http://127.0.0.1:{port}"}












@pytest.mark.parametrize("control,width", [("menu", 1040), ("cover", 1440)])
def test_playlist_play_starts_selected_track_in_playlist(song_app, page, control, width):
    store, source = song_app["store"], song_app["source"]
    title = "Revenge Of The Wankers (Kora Remix) (feat. Scarlett De La Torre)"
    track = store.tracks.upsert_track("second", title, "Nirvana", "A long album name with useful identity", 270,
                                     thumbnail="/static/road-trip-hero.webp")
    store.tracks.set_track_genre(track, "Turkish")
    store.playlists.set_playlist_tracks(source, store.playlists.get_playlist_track_ids(source) + [track])
    page.set_viewport_size({"width": width, "height": 1000})
    page.route("**/api/music/play", lambda route: route.fulfill(json={"status": "playing"}))
    page.goto(f"{song_app['base']}/playlist/{source}")
    row = page.locator('tr.srow[data-vid="second"]')
    assert row.locator('td').nth(4).bounding_box()['width'] >= 80
    assert row.bounding_box()['height'] < 250
    expect(row.get_by_role('link', name='Nirvana', exact=True)).to_be_visible()
    page.get_by_role('button', name='Artist', exact=True).click()
    expect(row).to_be_visible()

    def play():
        with page.expect_request(lambda request: request.url.endswith("/api/music/play") and request.method == "POST") as request:
            if control == "cover":
                row.hover()
                row.locator(".pl-play").click()
            else:
                row.get_by_role("button", name=f"More actions for {title}").click()
                page.get_by_role("menuitem", name="Play", exact=True).click()
        assert request.value.post_data_json == {'kind': 'playlist', 'id': source, 'start_index': 1}

    play()
    # Both manual updates and enrichment replace a complete row with this fragment.
    response = page.request.post(f"{song_app['base']}/playlist/{source}/track-year",
                                 form={"video_id": "second", "year": "2019"})
    assert response.ok
    page.evaluate("html => enrichPanel(1).applyRow({video_id: 'second', row_html: html})",
                  response.text())
    expect(row.get_by_text("2019", exact=True)).to_be_visible()
    play()




















@pytest.mark.parametrize('surface', ['playlist'])
@pytest.mark.parametrize('width', [1280])
def test_metadata_dialog_edits_all_fields_and_restores_originals(song_app, page, surface, width):
    store = song_app['store']
    tid = store.tracks.upsert_track('owned-song', 'Owned Song', 'Artist & Friends', 'Album', 180,
                                   album_browse_id='MPRE_owned')
    artist_id = store.artists.track_credits(tid)[0]['artist_id']
    store.collection.add_saved_album({'browse': 'MPRE_owned', 'title': 'Album', 'artist': 'Artist & Friends',
                                      'year': '2000', 'thumbnail': ''})
    seed_enrichment(store, tid, 'Electronic', '1995')
    provider_result(store, tid, 'musicbrainz', {'genre': 'Electronic'}, now=time())
    provider_result(store, tid, 'discogs', {'genre': 'Art Pop'}, now=time())
    path = f"/playlist/{song_app['source']}" if surface == 'playlist' else '/album?browse=MPRE_owned'
    errors = []
    page.on('pageerror', lambda error: errors.append(error.stack))
    page.set_viewport_size({'width': width, 'height': 850})
    page.goto(song_app['base'] + path)
    row = page.locator('tr.srow[data-vid="owned-song"]')
    expect(row.locator('input[type="text"], .editpen, .resetpen, .genre-info')).to_have_count(0)
    trigger = row.get_by_role('button', name='More actions for Owned Song')
    trigger.click()
    page.get_by_role('menuitem', name='Edit Metadata').click()
    dialog = page.get_by_role('dialog', name='Edit Metadata')
    expect(dialog.get_by_label('Title', exact=True)).to_be_focused()
    expect(dialog.get_by_label('Title', exact=True)).to_have_value('Owned Song')
    expect(dialog.get_by_label('Artist', exact=True)).to_have_value('Artist & Friends')
    expect(dialog.get_by_label('Genre', exact=True)).to_have_value('Electronic')
    expect(dialog.get_by_label('Year', exact=True)).to_have_value('1995')
    dialog.get_by_label('Title', exact=True).fill('Unsaved title')
    page.keyboard.press('Escape')
    expect(trigger).to_be_focused()
    assert store.tracks.metadata_for_video('owned-song')['title'] == 'Owned Song'
    trigger.click()
    page.get_by_role('menuitem', name='Edit Metadata').click()
    expect(dialog.get_by_label('Title', exact=True)).to_have_value('Owned Song')
    dialog.get_by_label('Title', exact=True).fill('Fixed title')
    dialog.get_by_label('Artist', exact=True).fill('Fixed artist')
    dialog.get_by_role('button', name='Art Pop discogs').click()
    dialog.get_by_label('Year', exact=True).fill('1998')
    assert dialog.evaluate('el => el.scrollWidth <= el.clientWidth')
    for _ in range(12):
        page.keyboard.press('Tab')
        assert dialog.evaluate('el => el.contains(document.activeElement)')
    dialog.get_by_role('button', name='Save changes').click()
    expect(row.locator('.ptitle')).to_have_text('Fixed title')
    expect(row.locator('.alink').first).to_have_text('Fixed artist')
    expect(row.locator('[data-artist-credit] a')).to_have_attribute('href', f'/artist?artist_id={artist_id}')
    expect(row.locator('.gtag')).to_have_text('Art Pop')
    expect(row.locator('.ydisplay')).to_have_text('1998')
    expect(row).to_have_attribute('data-genre', 'art pop')
    expect(row).to_have_attribute('data-year', '1998')
    row.get_by_role('button', name='More actions for Fixed title').click()
    page.get_by_role('menuitem', name='Edit Metadata').click()
    dialog.get_by_role('button', name='Restore original title').click()
    dialog.get_by_role('button', name='Restore original artist').click()
    dialog.get_by_label('Genre', exact=True).fill('')
    dialog.get_by_label('Year', exact=True).fill('')
    dialog.get_by_role('button', name='Save changes').click()
    expect(row.locator('.ptitle')).to_have_text('Owned Song', use_inner_text=True)
    expect(row.locator('.gtag')).to_have_count(0)
    expect(row.locator('.ydisplay')).to_have_text('—')
    assert not errors




def test_metadata_player_updates_only_the_matching_recording_or_video(song_app, page):
    page.goto(f"{song_app['base']}/playlist/{song_app['source']}")
    result = page.evaluate('''() => {
        const player = playerStatus();
        const edit = {recordingId: 10, title: 'Corrected', artist: 'Corrected artist'};
        player.updateMetadata(edit);
        const idle = player.nowPlaying === null;
        player.nowPlaying = {recording_id: 20, title: 'Other song', artist: 'Other artist'};
        player.updateMetadata(edit);
        const other = player.nowPlaying.title;
        player.nowPlaying = {recording_id: 10, video_id: 'youtube-video', title: 'Old', artist: 'Old artist'};
        player.updateMetadata(edit);
        const current = {...player.nowPlaying};
        player.updateMetadata({videoId: 'youtube-video', title: 'Video edit', artist: 'Video artist'});
        return {idle, other, current, youtubeVideo: player.nowPlaying.title,
                invalidKey: Object.hasOwn(player.metadataOverrides, 'undefined')};
    }''')
    assert result == {'idle': True, 'other': 'Other song',
                      'current': {'recording_id': 10, 'video_id': 'youtube-video',
                                  'title': 'Corrected', 'artist': 'Corrected artist'},
                      'youtubeVideo': 'Video edit', 'invalidKey': False}


def test_metadata_save_failure_preserves_edits_for_retry(song_app, page, action_evidence):
    posts = []
    page.on('request', lambda request: posts.append(request.url)
            if request.method == 'POST' and request.url.endswith('/songs/metadata') else None)
    page.goto(f"{song_app['base']}/playlist/{song_app['source']}")
    assert page.evaluate('!!(window.originalPlayer = document.querySelector(".global-now-playing"))')
    page.get_by_role('button', name='More actions for Owned Song').click()
    page.get_by_role('menuitem', name='Edit Metadata').click()
    dialog = page.get_by_role('dialog', name='Edit Metadata')
    title = dialog.get_by_label('Title', exact=True)
    expect(title).to_have_value('Owned Song')
    title.fill('Retry this title')
    page.route('**/songs/metadata', lambda route: route.fulfill(
        status=503, json={'detail': 'internal-diagnostic-879: write rejected'}))
    dialog.get_by_role('button', name='Save changes').click()
    expect(dialog).to_be_visible()
    expect(dialog.get_by_role('status')).to_have_text(
        'This edit was not confirmed. Review your changes before saving again. Currently saved title “Owned Song”.')
    expect(title).to_have_value('Retry this title')
    expect(dialog.get_by_role('button', name='Save changes')).to_be_enabled()
    assert len(posts) == 1
    assert_quiet_action(page)
    page.screenshot(path=action_evidence + '-metadata-unconfirmed.png')
    dialog.get_by_role('button', name='Cancel', exact=True).click()
    expect(page.locator('.song-edit-status').first).to_have_text('Edit not confirmed')
    expect(page.locator('#toasts [role="alert"]')).to_have_count(0)
    page.get_by_role('button', name='More actions for Owned Song').click()
    expect(page.get_by_role('menuitem', name='Edit Metadata')).to_contain_text('Edit not confirmed')
    page.get_by_role('menuitem', name='Edit Metadata').click()
    expect(dialog.get_by_role('status')).to_have_text(
        'This edit was not confirmed. Review your changes before saving again. Currently saved title “Owned Song”.')
    expect(title).to_have_value('Retry this title')
    assert song_app['store'].tracks.metadata_for_video('owned-song')['title'] == 'Owned Song'
    assert len(posts) == 1
    page.unroute('**/songs/metadata')
    dialog.get_by_role('button', name='Save changes').click()
    expect(page.locator('tr.srow .ptitle')).to_have_text('Retry this title')
    expect(dialog).not_to_be_visible()
    expect(page.locator('.song-edit-status')).to_have_count(0)
    assert len(posts) == 2
    assert page.evaluate('window.originalPlayer === document.querySelector(".global-now-playing")')


@pytest.mark.parametrize('recovery', ['immediate', 'check-button'])
def test_metadata_lost_receipt_reads_back_without_another_write(song_app, page, recovery):
    requests = []
    reads_available = True

    def intercept(route):
        requests.append(route.request.method)
        if route.request.method == 'POST':
            assert route.fetch().ok
            route.abort()
        elif reads_available:
            route.continue_()
        else:
            route.abort()

    page.route('**/songs/metadata*', intercept)
    page.goto(f"{song_app['base']}/playlist/{song_app['source']}")
    assert page.evaluate('!!(window.originalPlayer = document.querySelector(".global-now-playing"))')
    row = page.locator('tr.srow[data-vid="owned-song"]')
    row.get_by_role('button', name='More actions for Owned Song').click()
    page.get_by_role('menuitem', name='Edit Metadata').click()
    dialog = page.get_by_role('dialog', name='Edit Metadata')
    title = dialog.get_by_label('Title', exact=True)
    expect(title).to_have_value('Owned Song')
    title.fill('  Recovered title  ')
    reads_available = recovery == 'immediate'
    dialog.get_by_role('button', name='Save changes').click()
    expected_requests = ['GET', 'POST', 'GET']
    if recovery != 'immediate':
        check = dialog.get_by_role('button', name='Check saved changes')
        expect(check).to_be_enabled()
        expect(title).to_have_value('  Recovered title  ')
        expect(row.locator('.ptitle')).to_have_text('Owned Song')
        assert requests == expected_requests
        reads_available = True
        expected_requests.append('GET')
        if recovery == 'reopen':
            dialog.get_by_role('button', name='Cancel').click()
            row.get_by_role('button', name='More actions for Owned Song').click()
            page.get_by_role('menuitem', name='Edit Metadata').click()
            expect(title).to_have_value('Recovered title')
            expect(dialog.get_by_role('button', name='Save changes')).to_be_enabled()
        else:
            check.click()
    expect(row.locator('.ptitle')).to_have_text('Recovered title')
    expect(row.locator('.song-edit-status')).to_have_count(0)
    if recovery != 'reopen':
        expect(dialog).not_to_be_visible()
    assert requests == expected_requests
    assert song_app['store'].tracks.metadata_for_video('owned-song')['title'] == 'Recovered title'
    assert page.evaluate('window.originalPlayer === document.querySelector(".global-now-playing")')
    assert_quiet_action(page)


@pytest.mark.parametrize('submitted, saved, commits', [
    ('house', 'House', True), ('rap', 'Hip Hop', True), ('house', 'Techno', False),
])
def test_metadata_lost_genre_receipt_uses_catalog_identity(song_app, page, submitted, saved, commits):
    store = song_app['store']
    tid = store.tracks.metadata_for_video('owned-song')['track_id']
    store.tracks.set_track_genre(tid, 'Techno')
    posts = []

    def intercept(route):
        if route.request.method != 'POST':
            route.continue_()
            return
        posts.append(route.request.post_data_json['genre'])
        if commits:
            assert route.fetch().ok
        route.abort()

    page.route('**/songs/metadata*', intercept)
    try:
        page.goto(f"{song_app['base']}/playlist/{song_app['source']}")
        row = page.locator('tr.srow[data-vid="owned-song"]')
        row.get_by_role('button', name='More actions for Owned Song').click()
        page.get_by_role('menuitem', name='Edit Metadata').click()
        dialog = page.get_by_role('dialog', name='Edit Metadata')
        genre = dialog.get_by_label('Genre', exact=True)
        expect(genre).to_have_value('Techno')
        genre.fill(submitted)
        dialog.get_by_role('button', name='Save changes').click()

        if commits:
            expect(dialog).to_be_hidden(timeout=15000)
            expect(row.locator('.song-edit-status')).to_have_count(0)
        else:
            expect(dialog.get_by_role('status')).to_contain_text('Currently saved genre “Techno”.', timeout=15000)
            expect(genre).to_have_value(submitted)
            expect(dialog.get_by_role('button', name='Save changes')).to_be_enabled()
        expect(row.locator('.gtag')).to_have_text(saved)
        assert store.tracks.metadata_for_video('owned-song')['genre'] == saved
        assert posts == [submitted]
        assert_quiet_action(page)
    finally:
        page.unroute_all(behavior='wait')


@pytest.mark.parametrize('accepted', [True, False])
def test_metadata_pending_save_cannot_retire_a_replacement_dialog(
        song_app, page, monkeypatch, action_evidence, accepted):
    store = song_app['store']
    tid = store.tracks.upsert_track('other-song', 'Other Song', 'Another Artist', None, 180)
    store.playlists.set_playlist_tracks(song_app['source'],
        store.playlists.get_playlist_track_ids(song_app['source']) + [tid])
    entered, release = threading.Event(), threading.Event()
    recording = store.conn.execute('SELECT recording_id FROM track_sources WHERE video_id=?',
                                   ('owned-song',)).fetchone()[0]
    update = store.tracks.update_recording_metadata
    writes = []

    def pending(recording, values, **kwargs):
        writes.append(recording)
        entered.set()
        assert release.wait(10)
        if not accepted:
            raise RuntimeError('internal-diagnostic-879: delayed write rejected')
        return update(recording, values, **kwargs)

    monkeypatch.setattr(store.tracks, 'update_recording_metadata', pending)
    page.goto(f"{song_app['base']}/playlist/{song_app['source']}")
    row = page.locator('tr.srow[data-vid="owned-song"]')
    row.get_by_role('button', name='More actions for Owned Song').click()
    page.get_by_role('menuitem', name='Edit Metadata').click()
    dialog = page.get_by_role('dialog', name='Edit Metadata')
    expect(dialog.get_by_label('Title', exact=True)).to_have_value('Owned Song')
    dialog.get_by_label('Genre', exact=True).fill('Dream Metal')
    try:
        dialog.get_by_role('button', name='Save changes').click(click_count=2)
        assert entered.wait(5)
        expect(dialog).to_be_visible()
        expect(dialog.get_by_role('button', name='Saving…')).to_be_disabled()
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        row.get_by_role('button', name='More actions for Owned Song').click()
        page.get_by_role('menuitem', name='Edit Metadata').click()
        expect(dialog.get_by_text('Loading metadata…')).to_be_visible()
        expect(dialog.get_by_role('button', name='Save changes')).to_be_disabled()
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        page.get_by_role('button', name='More actions for Other Song').click()
        page.get_by_role('menuitem', name='Edit Metadata').click()
        expect(dialog.get_by_label('Title', exact=True)).to_have_value('Other Song')
        dialog.get_by_label('Genre', exact=True).fill('Other draft')
        release.set()
        if accepted:
            expect(row.locator('.gtag')).to_have_text('Dream Metal')
        else:
            expect(row.locator('.song-edit-status')).to_have_text('Edit not confirmed')
        expect(dialog).to_be_visible()
        expect(dialog.get_by_label('Title', exact=True)).to_have_value('Other Song')
        expect(dialog.get_by_label('Genre', exact=True)).to_have_value('Other draft')
        expect(dialog.get_by_role('button', name='Save changes')).to_be_enabled()
        assert writes == [recording]
        assert_quiet_action(page)
        page.screenshot(path=action_evidence + '-metadata-replacement.png')
    finally:
        release.set()


@pytest.mark.parametrize('action,outcome,replacement_pending', [
    ('create', 'confirmed', False),
    ('add', 'partial', True),
])
def test_playlist_reply_stays_with_its_submission_after_back(
        song_app, page, action, outcome, replacement_pending):
    store = song_app['store']
    catalog = {video: _track(video, title, artist, 180, set_video_id=video + '-set')
               for video, title, artist in [('owned-song', 'Owned Song', 'Artist & Friends'),
                                            ('other-song', 'Other Song', 'Other Artist')]}
    song_app['main']._catalog.update(catalog)
    song_app['other']._catalog.update(catalog)
    song_app['other']._tracks['DEST'] = [catalog['other-song']]
    other = store.tracks.upsert_track('other-song', 'Other Song', 'Other Artist', '', 180)
    store.playlists.set_playlist_tracks(song_app['destination'], [other])
    source = f"{song_app['base']}/playlist/{song_app['source']}"
    destination = f"{song_app['base']}/playlist/{song_app['destination']}"
    held = []
    def hold(route):
        held.append(route)

    page.set_viewport_size({'width': 1440, 'height': 960})
    page.route('**/songs/create-playlist', hold)
    page.route('**/songs/add-to-playlist', hold)
    page.goto(destination)
    page.evaluate('''() => {
        window.originalSongDialog = document.querySelector('.song-playlist-dialog');
        window.songUpdates = [];
        window.playlistReplies = 0;
        window.addEventListener('song-playlist-updated', event => songUpdates.push(event.detail.video_id));
        const fetch = window.fetch.bind(window);
        window.fetch = async (url, options) => {
            const response = await fetch(url, options);
            if (url !== '/songs/create-playlist' && url !== '/songs/add-to-playlist') return response;
            const parse = response.json.bind(response);
            response.json = async () => {
                const data = await parse();
                requestAnimationFrame(() => window.playlistReplies++);
                return data;
            };
            return response;
        };
    }''')
    page.evaluate('url => navigation.navigate(url).finished', source)
    dialog = page.locator('.song-playlist-dialog')

    def open_action(song, menu_item):
        page.get_by_role('button', name=f'More actions for {song}').click()
        page.get_by_role('menuitem', name=menu_item, exact=True).click()

    def submit(button, video):
        with page.expect_request(lambda request: request.method == 'POST' and '/songs/' in request.url):
            dialog.get_by_role('button', name=button, exact=True).click()
        expect(dialog.get_by_role('button', name='Saving…')).to_be_disabled()
        assert len(held) == 1
        route = held.pop()
        assert route.request.post_data_json['song']['video_id'] == video
        return route

    if action == 'create':
        open_action('Owned Song', 'Create playlist from song')
        dialog.get_by_label('Playlist name').fill('First action mix')
        first = submit('Create playlist', 'owned-song')
        assert first.request.post_data_json['name'] == 'First action mix'
    else:
        open_action('Owned Song', 'Add song to playlist')
        dialog.get_by_role('radio', name='Evening mix', exact=False).check()
        first = submit('Add song', 'owned-song')
        assert first.request.post_data_json['playlist_id'] == song_app['destination']
    if outcome == 'confirmed':
        receipt = first.fetch()
        assert receipt.ok, receipt.text()
        playlist = int(receipt.json()['url'].rsplit('/', 1)[-1])
        videos = [row['video_id'] for row in store.charts.playlist_tracks_detail(playlist)]
        assert videos == (['owned-song'] if action == 'create' else ['other-song', 'owned-song'])

    page.evaluate('() => navigation.back().finished')
    assert dialog.evaluate('element => element === window.originalSongDialog')
    open_action('Other Song', 'Create playlist from song')
    name = dialog.get_by_label('Playlist name')
    expect(name).to_have_value('Other Song')
    name.fill('Second action draft')
    second = submit('Create playlist', 'other-song') if replacement_pending else None

    if outcome == 'confirmed':
        first.fulfill(response=receipt)
    elif outcome == 'rejected':
        first.fulfill(status=422, json={'code': 'main_account_required'})
    else:
        first.fulfill(json={'status': 'partial', 'added': False, 'title': 'Evening mix',
                            'message': 'YouTube has not confirmed this song’s addition.', 'url': destination})
    page.wait_for_function('window.playlistReplies === 1')
    expect(name).to_be_visible()
    expect(name).to_have_value('Second action draft')
    expect(dialog.locator('.song-action-error')).to_be_hidden()
    updates = ['owned-song'] if outcome == 'confirmed' else []
    assert page.evaluate('window.songUpdates') == updates

    if replacement_pending:
        expect(dialog.get_by_role('button', name='Saving…')).to_be_disabled()
    else:
        second = submit('Create playlist', 'other-song')
    assert second.request.post_data_json['name'] == 'Second action draft'
    receipt = second.fetch()
    assert receipt.ok and receipt.json()['added'] is True
    second.fulfill(response=receipt)
    expect(dialog.get_by_role('heading', name='Second action draft')).to_be_visible()
    open_playlist = dialog.get_by_role('link', name='Open playlist', exact=True)
    expect(open_playlist).to_be_focused()
    expect(open_playlist.locator('svg')).to_have_count(0)
    assert page.evaluate('window.songUpdates') == updates + ['other-song']
    assert not held
    expected_names = ['First action mix'] if action == 'create' and outcome == 'confirmed' else []
    expected_names += ['Second action draft']
    created = [playlist for playlist in store.playlists.get_playlists() if playlist.title in expected_names]
    assert sorted(playlist.title for playlist in created) == sorted(expected_names)
    assert not song_app['main'].created and not song_app['other'].added
    main, other = MirrorClient(), MirrorClient()
    other.playlists['DEST'] = {'title': 'Evening mix', 'description': '', 'tracks': []}
    clients = {song_app['main_id']: main, store.playlists.get_playlist(song_app['destination']).account_id: other}
    for playlist in created:
        assert settle_mirror(store.youtube, playlist.id, clients) == 'confirmed'
        remote = store.playlists.get_playlist(playlist.id).provider_playlist_id
        assert [track['videoId'] for track in main.playlists[remote]['tracks']] == [
            'other-song' if playlist.title == 'Second action draft' else 'owned-song']
    assert settle_mirror(store.youtube, song_app['destination'], clients) == 'confirmed'
    assert [track['videoId'] for track in other.playlists['DEST']['tracks']] == (
        ['other-song', 'owned-song'] if action == 'add' and outcome == 'confirmed' else ['other-song'])
    assert main.creations == len(created) and other.creations == 0


def test_metadata_lookup_preserves_draft_and_disposes_stream_on_navigation(
        song_app, page, monkeypatch, action_evidence):
    store = song_app['store']
    tid = store.playlists.get_playlist_track_ids(song_app['source'])[0]
    store.tracks.set_track_genre(tid, 'Jazz')
    release = threading.Event()
    attempts = []

    def lookup(current, tracks, _config, progress):
        attempts.append(tracks[0]['id'])
        if len(attempts) == 1:
            raise RuntimeError('internal-diagnostic-879: provider failed')
        progress({'type': 'info', 'warning': True, 'text': 'internal-diagnostic-879: provider warning'})
        assert release.wait(10)
        for provider in ('discogs', 'lastfm'):
            provider_result(current, tracks[0]['id'], provider, {'genre': 'Ambient'},
                            now=time(), run_id='lookup')
        progress({'type': 'done'})

    monkeypatch.setattr('yt_playlist.providers.waterfall.run_waterfall', lookup)
    page.add_init_script('''
      window.genreStreams = [];
      const Source = window.EventSource;
      window.EventSource = class extends Source {
        constructor(url, ...args) { super(url, ...args); if (url.includes('/genre-lookup/')) window.genreStreams.push(this); }
      };
    ''')
    page.goto(f"{song_app['base']}/playlist/{song_app['source']}")
    assert page.evaluate('!!(window.originalPlayer = document.querySelector(".global-now-playing"))')
    page.get_by_role('button', name='More actions for Owned Song').click()
    page.get_by_role('menuitem', name='Edit Metadata').click()
    dialog = page.get_by_role('dialog', name='Edit Metadata')
    expect(dialog.get_by_label('Title', exact=True)).to_have_value('Owned Song')
    expect(dialog.get_by_label('Genre', exact=True)).to_have_value('Jazz')
    dialog.get_by_label('Genre', exact=True).fill('Dream Metal')
    lookup_button = dialog.get_by_role('button', name='Look up genres')
    try:
        lookup_button.click()
        expect(dialog.get_by_role('status')).to_have_text('Genre lookup did not finish. Your changes are kept.')
        expect(lookup_button).to_be_enabled()
        lookup_button.click()
        expect(dialog.get_by_role('status')).to_have_text('Some suggestions are not available yet. Checking the rest…')
        expect(dialog.get_by_label('Genre', exact=True)).to_have_value('Dream Metal')
        assert_quiet_action(page)
        release.set()
        option = dialog.get_by_role('button', name='Ambient discogs, lastfm', exact=True)
        expect(option).to_be_visible()
        expect(dialog.get_by_label('Genre', exact=True)).to_have_value('Dream Metal')
        option.click()
        expect(dialog.get_by_label('Genre', exact=True)).to_have_value('Ambient')
        page.screenshot(path=action_evidence + '-metadata-suggestions.png')
        release.clear()
        lookup_button.click()
        expect(dialog.get_by_role('status')).to_have_text('Some suggestions are not available yet. Checking the rest…')
        page.evaluate("window.navigation.navigate('/playlists')")
        expect(page).to_have_url(song_app['base'] + '/playlists')
        expect(dialog).not_to_be_visible()
        assert page.evaluate('window.genreStreams.length === 3 && window.genreStreams.every(stream => stream.readyState === EventSource.CLOSED)')
        assert page.evaluate('window.originalPlayer === document.querySelector(".global-now-playing")')
        assert store.tracks.metadata_for_video('owned-song')['genre'] == 'Jazz'
    finally:
        release.set()


def test_radio_alternates_and_similar_bookmarks_toggle_without_playback(song_app, page, monkeypatch):
    from yt_playlist.rec import embed

    store = song_app["store"]
    alt_video = "altvideo001"
    lib_video = "libvideo001"
    similar_video = "simvideo001"
    seed_key = store.tracks.identity_key_for_video("owned-song")
    store.tracks.upsert_track(lib_video, "Library Match", "Lib Artist", "Lib Album", 180, 1)
    lib_key = store.tracks.identity_key_for_video(lib_video)
    sim_key = store.discovery.upsert_discovered_track(
        "similar song|similar artist", similar_video, "Similar Song", "Similar Artist",
        "Sim Album", "MPREsim", None, None, None, 1000.)
    monkeypatch.setattr(
        embed, "track_neighbors",
        lambda s, key, topn=12: [(lib_key, 0.95), (sim_key, 0.91)] if key == seed_key else [],
    )

    main_client = song_app["main"]
    mirrored_tokens = []

    def fake_search(query, filter=None, **kwargs):
        # Video alternate without feedbackTokens still saves locally.
        return [{
            "videoId": alt_video, "title": "Owned Song (Acoustic)",
            "artists": [{"name": "Artist & Friends", "id": "UCartist"}],
            "album": {"name": "Acoustic Sessions", "id": "MPREac"},
            "duration": "3:15", "resultType": "video",
            "thumbnails": [{"url": "https://example.com/alt.jpg"}],
        }]

    main_client.search = fake_search
    main_client.edit_song_library_status = lambda tokens: (
        mirrored_tokens.append(tokens), {"feedbackResponses": [{"isProcessed": True}]}
    )[1]

    plays = []
    held_routes = []
    page.route("**/api/music/play", lambda route: (plays.append(route.request.url), route.fulfill(json={"status": "playing"})))
    page.route("**/play", lambda route: (plays.append(route.request.url), route.fulfill(json={"ok": True})))

    page.goto(f"{song_app['base']}/playlist/{song_app['source']}")
    page.evaluate("""() => {
      const btn = document.querySelector('.song-menu-trigger');
      const song = JSON.parse(btn.dataset.song);
      window.dispatchEvent(new CustomEvent('song-menu-open', {
        detail: { trigger: btn, song, context: { radio: true, play_url: '/track/owned-song' } }
      }));
    }""")

    # Menu order (d): "Find alternate versions" appears directly beneath "Songs like this".
    menu_labels = [
        text.strip() for text in page.locator('#song-action-menu [role="menuitem"]').all_inner_texts()
        if text.strip()
    ]
    assert menu_labels[menu_labels.index("Songs like this") + 1] == "Find alternate versions"

    # Modal-first loading state (a): modal opens immediately with waiting message while request is held.
    def hold_once(route):
        held_routes.append(route)
    page.route("**/alternates*", hold_once)
    page.get_by_role("menuitem", name="Find alternate versions", exact=True).click()
    modal = page.locator("#alternates-modal .modal")
    expect(modal).to_be_visible()
    expect(modal.get_by_text("Searching YouTube…")).to_be_visible()
    assert len(held_routes) == 1
    page.unroute("**/alternates*", hold_once)
    held_routes.pop(0).continue_()

    row = modal.locator(f'.alt-row[data-video-id="{alt_video}"]')
    expect(row.locator("a.alt-title")).to_have_text("Owned Song (Acoustic)")
    expect(row.locator(".pl-play")).to_be_attached()
    row.hover()
    expect(row.locator(".pl-play")).to_be_visible()

    # Instant optimistic toggle (b & c): flips immediately before /track/collection responds, works without tokens.
    bookmark = row.locator("button.music-search-add")
    expect(bookmark).to_have_attribute("aria-pressed", "false")
    page.route("**/track/collection", hold_once)
    bookmark.click()
    expect(bookmark).to_have_attribute("aria-pressed", "true")
    expect(bookmark).to_have_attribute("aria-label", "Remove from library: Owned Song (Acoustic)")
    expect(row.get_by_text("Adding…")).to_have_count(0)
    assert len(held_routes) == 1
    page.unroute("**/track/collection", hold_once)
    with page.expect_response(lambda res: res.url.endswith("/track/collection") and res.status == 200):
        held_routes.pop(0).continue_()
    assert store.tracks.song_library_membership(alt_video)["owned"] is True

    with page.expect_request(lambda req: req.url.endswith("/track/collection") and req.method == "POST"):
        bookmark.click()
    expect(bookmark).to_have_attribute("aria-pressed", "false")
    modal.get_by_role("button", name="Close", exact=True).click()
    expect(modal).to_be_hidden()

    # "Songs like this" in On Air context (e & f): opens modal with waiting message immediately, removes
    # stale library subtitle, and renders Collection bookmark only on Discovery rows.
    page.evaluate("""() => {
      const btn = document.querySelector('.song-menu-trigger');
      const song = JSON.parse(btn.dataset.song);
      window.dispatchEvent(new CustomEvent('song-menu-open', {
        detail: { trigger: btn, song, context: { radio: true, play_url: '/track/owned-song' } }
      }));
    }""")
    page.route("**/similar*", hold_once)
    page.get_by_role("menuitem", name="Songs like this", exact=True).click()
    similar_modal = page.locator("#similar-modal .modal")
    expect(similar_modal).to_be_visible()
    expect(similar_modal.get_by_text("Finding similar songs…")).to_be_visible()
    assert len(held_routes) == 1
    page.unroute("**/similar*", hold_once)
    held_routes.pop(0).continue_()

    expect(similar_modal.get_by_text("Similar songs from your library")).to_have_count(0)
    lib_row = similar_modal.locator(f'.alt-row[data-video-id="{lib_video}"]')
    expect(lib_row.locator("a.alt-title")).to_have_text("Library Match")
    expect(lib_row.locator("button.music-search-add")).to_have_count(0)

    sim_row = similar_modal.locator(f'.alt-row[data-video-id="{similar_video}"]')
    expect(sim_row.locator("a.alt-title")).to_have_text("Similar Song")
    sim_row.hover()
    expect(sim_row.locator(".pl-play")).to_be_visible()
    sim_bookmark = sim_row.locator("button.music-search-add")
    expect(sim_bookmark).to_have_attribute("aria-pressed", "false")
    with page.expect_request(lambda req: req.url.endswith("/track/collection") and req.method == "POST"):
        sim_bookmark.click()
    expect(sim_bookmark).to_have_attribute("aria-pressed", "true")

    assert plays == []
    assert store.player_events.player_events_since(0, kind="alt_version") == []
