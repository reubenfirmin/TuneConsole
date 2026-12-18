"""Album page: renders the track table, and creates a playlist from the album."""
from contextlib import ExitStack
import json
import sys

import pytest

from tests.conftest import FakeClient
from tests.home_fixture_support import home_page_bytecode, publish_album_pool, without_metadata_providers
from tests.store_fixture_support import bounded_consumer_schema, uncontended_file_consumer_store as store
from tests.test_music_search import wait_for_projection
from yt_playlist.core.onboarding_progress import MAIN_PATH
from yt_playlist.rec import choice_evidence
from tests.web_support import account_client


pytestmark = pytest.mark.usefixtures('without_metadata_providers')


@pytest.fixture(scope='module')
def _pristine_current_schema():
    # Album controls read the two actual genres represented by this catalog.
    with bounded_consumer_schema((('jazz', 'Jazz'), ('techno', 'Techno')), snapshot_guards=False) as schema:
        yield schema


@pytest.fixture(autouse=True)
def album_routes(store, monkeypatch, home_page_bytecode):
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import album, app_update, audio_vibes, home, taste

    # Retain the real bridge: album playback and the shared clock use it below.
    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [module.build(ctx)
        for module in (album, app_update, audio_vibes, home, taste)])
    templates = webapp.Jinja2Templates

    def compiled_templates(*args, **kwargs):
        result = templates(*args, **kwargs)
        result.env.bytecode_cache = home_page_bytecode
        return result

    monkeypatch.setattr(webapp, 'Jinja2Templates', compiled_templates)
    # A single owned portal serves each client's requests. Shutdown drains app
    # work before its Store fixture closes, including on assertion failures.
    make_client = _client
    with ExitStack() as clients:
        def managed_client(database):
            client, remote, identity = make_client(database)
            return clients.enter_context(client), remote, identity

        monkeypatch.setattr(sys.modules[__name__], '_client', managed_client)
        yield


@pytest.fixture
def returning_album_listener(store):
    from tests.rec.test_album_menu import records
    from yt_playlist.repos import album_catalog as albums
    # These consumers serve an earned destination even while its output is
    # unavailable. Fresh-user progression tests retain the real readiness gates.
    store.onboarding_progress.record(1, usable=MAIN_PATH, setup_complete=True)
    with store.conn:
        for item in [*records(),
                     {'browse_id': 'MPREb_x', 'title': 'The Album', 'artist': 'Artist X'}]:
            albums.observe(store.conn,item['browse_id'],title=item['title'],artist=item['artist'],
                           genre=item.get('genre'),year=item.get('year'))


def album_choices_page(client, store):
    response = client.get('/home/album-choices')
    assert response.status_code == 200, response.text
    wait_for_projection(lambda: store.playback_feedback.pending(), 0)
    return response


def test_unsaved_album_reads_plays_without_album_membership_and_refreshes_locally(store):
    from types import SimpleNamespace
    from yt_playlist.library import live_plays
    import re
    client, fc, iid = _client(store)
    # This recording was heard without being saved, or assigned to an album.
    message = {'type': 'play', 'videoId': 'v1', 'title': 'One', 'artist': 'Artist X',
               'playlist': '', 'brandId': '', 'metadataVerified': True}
    assert live_plays.handle_play_event(SimpleNamespace(store=store), message, 1000)
    wait_for_projection(lambda: store.playback_feedback.pending(), 0)
    html = client.get('/album?browse=MPREb_x').text
    assert re.search(r'<tr[^>]*data-vid="v1"[^>]*data-plays="1"', html)
    assert not store.collection.saved_album_ids()
    # Polling reads the ledger without opening a catalogue connection.
    fc.get_album = lambda *args: (_ for _ in ()).throw(AssertionError('No network during polling'))
    response = client.get('/album/track-plays?videos=v1,v2,unknown')
    assert response.status_code == 200 and response.json() == {'plays': {'v1': 1, 'v2': 0, 'unknown': 0}}
    assert response.headers['cache-control'] == 'no-store'
    # A large table is still one request, not 500-item batches.
    response = client.post('/album/track-plays', json={'videos': [f'v{i}' for i in range(1001)]})
    assert response.status_code == 200 and len(response.json()['plays']) == 1001
    recording = store.charts.video_tracks_detail(['v1'])[0]['recording_id']
    response = client.post('/album/track-plays', json={'recordings': [recording]})
    assert response.json()['recordings'] == {str(recording): 1}
    assert response.headers['cache-control'] == 'no-store'
    assert client.post('/album/track-plays', json={'recordings': [-1]}).status_code == 422
    assert client.post('/album/track-plays', json={'videos': ['v' * 129]}).status_code == 400


def test_album_choices_serve_independently_of_missing_mix_preparation(store, monkeypatch, returning_album_listener):
    from yt_playlist.rec import album_choices, home_prepared
    c, _fc, _iid = _client(store)
    assert store.rec_proposals.get_proposals('home_prepared') is None
    publish_album_pool(store, [{'browse_id': 'MPREb_x', 'title': 'The Album', 'artist': 'Artist X',
                               'year': '2021', 'genre': 'Jazz', 'score': .9}], 1, context={'at': 1})

    def forbidden(*args, **kwargs):
        raise AssertionError('Album serving must not rank or wait for Mix tapes')

    monkeypatch.setattr(album_choices, 'prepare', forbidden)
    assert not hasattr(home_prepared, 'load')
    response = album_choices_page(c, store)
    assert response.status_code == 200
    assert 'aria-label="Play The Album"' in response.text
    assert 'class="gtag" title="Jazz"' in response.text
    assert 'class="gtag-label">Jazz</span>' in response.text
    assert 'album-familiarity--unknown' in response.text and 'role="meter"' not in response.text
    assert 'hx-trigger' not in response.text.split('>', 1)[0]
    assert len(store.rec_ledger.evidence().records('opportunity')) == 1


def test_album_choices_waiting_fragment_refreshes_until_worker_publishes(store, returning_album_listener):
    c, _fc, _iid = _client(store)
    waiting = album_choices_page(c, store)
    assert waiting.status_code == 200
    assert 'hx-get="/home/album-choices" hx-trigger="every 3s [' in waiting.text
    assert "document.visibilityState === 'visible'" in waiting.text
    publish_album_pool(store, [{'browse_id': 'MPREb_x', 'title': 'The Album', 'artist': 'Artist X'}], 1)
    ready = album_choices_page(c, store)
    assert 'The Album' in ready.text
    assert 'hx-get="/home/album-choices" hx-trigger="every 3s' not in ready.text


def test_refresh_excludes_the_held_four_without_editing_their_ledger(store, returning_album_listener):
    from tests.rec.test_album_menu import records
    c, _fc, _iid = _client(store)
    publish_album_pool(store, records(), 1)
    album_choices_page(c, store)
    original, = store.rec_ledger.evidence().records('opportunity')
    response = c.post('/home/album-choices/tune', data={'opportunity_id': original['id'], 'novelty': '50'})
    assert response.status_code == 200
    wait_for_projection(lambda: store.playback_feedback.pending(), 0)
    newer = [row for row in store.rec_ledger.evidence().records('opportunity') if row['id'] != original['id']]
    assert len(newer) == 1 and len(newer[0]['options']) == 4
    assert not {row['browse_id'] for row in original['options']} & {row['browse_id'] for row in newer[0]['options']}
    assert store.rec_ledger.evidence().get('opportunity', original['id']) == original
    album_choices_page(c, store)
    assert len(store.rec_ledger.evidence().records('opportunity')) == 2


def test_album_refresh_closes_only_the_requesting_tabs_offer(store, returning_album_listener):
    from tests.rec.test_album_menu import records
    c, _fc, _iid = _client(store)
    publish_album_pool(store, records(), 1, context={'revision': 'a'})
    assert album_choices_page(c, store).status_code == 200
    first, = store.rec_ledger.evidence().records('opportunity')
    publish_album_pool(store, records(), 1, context={'revision': 'b'})
    assert album_choices_page(c, store).status_code == 200
    second, = [row for row in store.rec_ledger.evidence().records('opportunity') if row['id'] != first['id']]
    assert store.rec_proposals.get_proposals('choice_window:albums')['opportunity_id'] == second['id']
    for held in (first, second):
        choice_evidence.respond(store, held['id'], 'visible', 1, visible=[held['options'][0]['id']])
    form = {'opportunity_id': first['id'], 'novelty': '50'}
    assert c.post('/home/album-choices/tune', data=form).status_code == 200
    wait_for_projection(lambda: store.playback_feedback.pending(), 0)
    # Retrying this tab's request must neither close the other tab nor duplicate
    # the close, even after the response has rendered a third offer.
    assert c.post('/home/album-choices/tune', data=form).status_code == 200
    wait_for_projection(lambda: store.playback_feedback.pending(), 0)
    closed = [row for row in store.rec_ledger.evidence().records('response') if row['kind'] == 'close']
    assert [row['opportunity_id'] for row in closed] == [first['id']]
    assert store.rec_ledger.evidence().get('opportunity', first['id']) == first
    assert store.rec_ledger.evidence().get('opportunity', second['id']) == second


@pytest.mark.parametrize('previous', ['', 'missing', 'x' * 65, 'wrong-format'])
def test_album_refresh_without_a_valid_held_offer_does_not_close_latest(store, previous, returning_album_listener):
    from tests.rec.test_album_menu import records
    c, _fc, _iid = _client(store)
    publish_album_pool(store, records(), 1)
    assert album_choices_page(c, store).status_code == 200
    choice_evidence.issue(store, 'mixes', [{'id': 'mix'}], 1, context={}, opportunity_id='wrong-format')
    assert c.post('/home/album-choices/tune', data={'opportunity_id': previous, 'novelty': '50'}).status_code == 200
    wait_for_projection(lambda: store.playback_feedback.pending(), 0)
    assert not store.rec_ledger.evidence().records('response')


def test_album_controls_capture_policy_and_surface_effective_values_in_taste(store, returning_album_listener):
    from tests.rec.test_album_menu import records
    from yt_playlist.rec import album_tuning
    c, _fc, _iid = _client(store)
    for album in records()[:6]:
        store.collection.add_saved_album({**album, 'browse': album['browse_id']})
    publish_album_pool(store, records(), 1, context={'at': 1})
    before = album_choices_page(c, store)
    assert 'Four albums. Take one' not in before.text
    assert 'Refresh selection' in before.text
    assert 'Use these settings for 4 hours.' in before.text
    assert 'Another set' not in before.text and 'Pick a record' not in before.text
    response = c.post('/home/album-choices/tune', data={
        'novelty': '100', 'genre': 'jazz'})
    assert response.status_code == 200
    wait_for_projection(lambda: store.playback_feedback.pending(), 0)
    assert album_tuning.state(store, 1)['genres'] == ['jazz']
    offers = store.rec_ledger.evidence().records('opportunity')
    offer = next(row for row in offers if all(item['genre'] == 'Jazz' for item in row['options']))
    policy = offer['album_menu']
    assert policy['controls'] == {'novelty': 1}
    assert policy['presentation'] == 'equal_album_stories_v2'
    assert policy['artist_cap'] == 1
    assert policy['discovery_requested'] == 4
    assert policy['discovery_offered'] == 3
    assert policy['coverage_gap'] == 1
    count = len(offers)
    album_choices_page(c, store)
    assert len(store.rec_ledger.evidence().records('opportunity')) == count
    taste = c.get('/taste/panels/settings')
    assert 'Effective in Albums: 100% · temporary' in taste.text
    assert 'Current genre filter: Jazz.' in taste.text
    assert taste.text.count('id="param-album_menu_novelty"') == 1
    assert 'One mood' not in response.text and 'Back catalog' not in response.text
    assert c.post('/taste/reset-album-tuning').headers['hx-refresh'] == 'true'
    assert not album_tuning.state(store, 1)['remaining']
    assert c.post('/home/album-choices/tune', data={
        'novelty': 'nan'}).status_code == 422


def test_new_album_state_issues_current_policy_without_rewriting_held_offers(store, returning_album_listener):
    from tests.rec.test_album_menu import records
    from yt_playlist.rec import album_choices
    c, _fc, _iid = _client(store)
    prepared = records()[6:10]
    target = prepared[0]
    payload = publish_album_pool(store, prepared, 1)
    assert album_choices_page(c, store).status_code == 200
    original, = store.rec_ledger.evidence().records('opportunity')
    assert all(item['classification'] == 'discovery' for item in original['options'])
    album_choices.set_feedback(store, target['browse_id'], 'known', 2)
    assert album_choices_page(c, store).status_code == 200
    changed = next(row for row in store.rec_ledger.evidence().records('opportunity') if row['id'] != original['id'])
    item = next(item for item in changed['options'] if item['browse_id'] == target['browse_id'])
    assert item['classification'] == 'known'
    assert changed['album_menu']['discovery_offered'] == 3
    held = store.rec_ledger.evidence().get('opportunity', original['id'])
    assert held == original
    assert store.rec_proposals.get_proposals('album_prepared') == payload
    assert store.rec_ledger.evidence().get('artifact', payload['album_pool']) == prepared


def test_album_notes_use_cached_sources_without_request_network_and_keep_held_identity(store, monkeypatch, returning_album_listener):
    from yt_playlist.providers import release_notes
    c, _fc, _iid = _client(store)
    album = {'browse_id': 'record', 'artist': 'Artist X', 'title': 'Record', 'score': .8}
    publish_album_pool(store, [album], 1)
    store.wiki.put('artist:artist x', 'artist', 'Artist X', {
        'title': 'Artist X', 'extract': 'An artist with a distinctive sound.',
        'url': 'https://en.wikipedia.org/wiki/Artist_X'}, 1)
    store.album_notes.publish('record', {'rating': {
        'value': 4.2, 'scale': 5, 'count': 18, 'source': 'Discogs community',
        'url': 'https://www.discogs.com/release/123'}, 'retry_at': 100}, 1)
    def forbidden(*args):
        raise AssertionError('Requests must never fetch editorial providers')
    monkeypatch.setattr(release_notes, 'fetch', forbidden)
    assert '4.2' in album_choices_page(c, store).text
    oid = store.rec_ledger.evidence().records('opportunity')[0]['id']
    publish_album_pool(store, [], 1)
    notes = c.get('/home/album-notes', params={'browse': 'record', 'opportunity': oid})
    assert notes.status_code == 200
    assert 'distinctive sound' not in notes.text
    assert 'Discogs community: 4.2 out of 5, 18 ratings' in notes.text
    assert 'album-stars-fill' in notes.text and 'width:84.0%' in notes.text
    assert 'arrow' not in notes.text and 'wikipedia.org' not in notes.text
    assert c.get('/home/album-notes?browse=unoffered').status_code == 404


def test_album_familiarity_uses_track_plays_without_counts_or_changing_held_experiment(store, returning_album_listener):
    c, _fc, iid = _client(store)
    entry = store.tracks.upsert_track('v1', 'One', 'Artist X', 'The Album', None,
                                     album_browse_id='MPREb_x')
    store.collection.cache_album_tracklist('MPREb_x', 'The Album', 'Artist X', None, [],
        entries=[{'entry_id': entry, 'track_number': 1}, {'entry_id': entry, 'track_number': 2}])
    store.tracks.upsert_track('other', 'Unrelated', 'Artist X', 'Other Album', None,
                             album_browse_id='other-album')
    store.history.record_history_plays(iid, 86400, [('one|artist x', 'today'), ('unrelated|artist x', 'today')],
                                      source_timezone='UTC')
    store.history.record_history_plays(iid, 2 * 86400, [('one|artist x', 'today')], source_timezone='UTC')
    publish_album_pool(store, [
        {'browse_id': 'MPREb_x', 'title': 'The Album', 'artist': 'Artist X', 'genre': 'Jazz'},
        {'browse_id': 'unknown', 'title': 'Unheard', 'artist': 'Other Artist'}], 1)
    response = album_choices_page(c, store)
    assert 'Listening familiarity for The Album: Familiar.' in response.text
    assert 'Listening familiarity for Unheard: Listening history unavailable' in response.text
    assert 'album-listening-meter' not in response.text and 'role="meter"' not in response.text
    assert 'complete album listens' in response.text
    original, = store.rec_ledger.evidence().records('opportunity')
    assert all('listening_plays' not in item for item in original['options'])
    for at in (2 * 86400 + 3600, 2 * 86400 + 7200):
        store.history.record_play_event(iid, 'one|artist x', 'v1', at, source_timezone='UTC')
    store.history.record_play_event(iid, 'one|artist x', 'v1', 3 * 86400 + 3600,
                                    source_timezone='UTC', context_choice=True)
    assert store.collection.album_listening_counts(['MPREb_x', 'unknown']) == {'MPREb_x': 4, 'unknown': 0}
    assert 'Listening familiarity for The Album: Frequently played.' in album_choices_page(c, store).text
    assert store.rec_ledger.evidence().records('opportunity') == [original]


def test_album_familiarity_is_stable_across_release_length_and_marks_partial_coverage():
    from yt_playlist.web.routes.home_discovery import _familiarity
    assert _familiarity({'plays': 20, 'tracks': 10, 'complete': True}) == _familiarity(
        {'plays': 2, 'tracks': 1, 'complete': True})
    assert _familiarity({'plays': 0, 'tracks': 10, 'complete': True})['level'] == 'unplayed'
    assert _familiarity({'plays': 1, 'tracks': 10, 'complete': True})['level'] == 'light'
    assert _familiarity({'plays': 20, 'tracks': 1, 'complete': False})['level'] == 'partial'


def _album(browse="MPREb_x"):
    return {browse: {
        "title": "The Album", "year": "2021",
        "artists": [{"name": "Artist X"}],
        "thumbnails": [{"url": "http://t/1.jpg", "width": 300, "height": 300}],
        "tracks": [{"title": "One", "videoId": "v1", "duration": "3:01", "artists": [{"name": "Artist X"}]},
                   {"title": "Two", "videoId": "v2", "duration": "2:40", "artists": [{"name": "Artist X"}]}],
    }}


def _client(store):
    albums = _album()
    fc = FakeClient(albums=albums, catalog={track['videoId']: track
                    for album in albums.values() for track in album['tracks']})
    client, iid, _ = account_client(store, fc)
    return client, fc, iid


def test_album_page_renders_table_and_create_form(store):
    c, _fc, _iid = _client(store)
    r = c.get("/album?browse=MPREb_x")
    assert r.status_code == 200
    assert "The Album" in r.text and "Artist X" in r.text
    assert "One" in r.text and "Two" in r.text                 # the track table
    assert "/album/create-playlist" in r.text                  # the create-playlist form
    assert 'aria-label="Save album to library" aria-pressed="false"' in r.text
    assert f'class="alink" href="/artist?artist_id={store.artists.resolve("Artist X")}"' in r.text
    recording = store.tracks.track_detail('v1')['recording_id']
    assert f'<a class="ptitle" href="/track/recording/{recording}"' in r.text
    assert f'data-playback-queue=\'{{"id": {recording}, "kind": "track"}}\'' in r.text
    assert 'library-hero release-hero album-release-hero has-art' in r.text
    assert 'album-page-head' not in r.text and 'album-detail.css' not in r.text
    assert 'data-vid="v1"' in r.text and 'data-vid="v2"' in r.text
    assert '>Plays<' in r.text and 'like-btn' in r.text
    assert 'More like this album' not in r.text
    assert "/album/MPREb_x/share.txt" in r.text
    assert 'aria-label="Enrich"' in r.text


def test_album_page_retains_prepared_companion_outside_the_catalog(store):
    c, _fc, _iid = _client(store)
    # The worker's companion is authoritative even when its tracks are absent
    # from the serving catalog. Preserve the full sequence in the save form.
    companion = [{'key': f'prepared-{i}', 'video_id': f'prepared-v{i}',
                  'title': f'Prepared companion {i}', 'artist': 'Worker artist'} for i in range(12)]
    publish_album_pool(store, [{'browse_id': 'MPREb_x', 'companion': companion}], 1)
    r = c.get('/album?browse=MPREb_x')
    assert r.status_code == 200
    assert r.context['companion'] == companion
    assert 'Continue from this record · 12 tracks' in r.text


def test_open_album_inline_keeps_the_complete_tracklist_and_simple_controls(store):
    import re
    c, _fc, _iid = _client(store)
    r = c.get('/album/inline?browse=MPREb_x&opportunity=held-menu')
    assert r.status_code == 200
    assert 'One' in r.text and 'Two' in r.text
    assert '<html' not in r.text and 'album-page-head' not in r.text
    assert f'/track/recording/{store.tracks.track_detail("v1")["recording_id"]}' in r.text
    assert '/album/feedback' not in r.text and 'Album page' not in r.text
    assert 'value="held-menu"' in r.text
    assert 'data-album-library="MPREb_x"' in r.text and 'albumLibrary(' in r.text
    assert re.search(r'<table class="track-table(?: [^"]*)?"', r.text)
    assert 'data-vid="v1"' in r.text
    assert 'album-inline-tracks' not in r.text
    assert not store.collection.saved_album_ids()
    assert not store.rec_ledger.evidence().records('response')


def test_unsaved_album_and_expansion_reuse_identical_standard_rows(store):
    import re
    c, _fc, _iid = _client(store)
    table = lambda html: re.search(r'(<table class="track-table(?: [^"]*)?".*?</table>)', html, re.S).group(1)
    page = table(c.get('/album?browse=MPREb_x').text)
    inline = table(c.get('/album/inline?browse=MPREb_x').text)
    assert page == inline
    assert page.count('<th ') == 10
    assert not store.collection.saved_album_ids()
    assert [t['video_id'] for t in store.charts.album_tracks_detail('MPREb_x')] == ['v1','v2']
    assert not store.rec_query.library_keys()


def test_album_fetch_retains_exact_video_lengths_for_the_shared_clock_without_saving(store):
    from yt_playlist.web.routes.bridge import _now_playing_snapshot
    c, fc, _iid = _client(store)
    fc._albums['MPREb_x']['audioPlaylistId'] = 'OLAK5uy_album'
    assert c.get('/album/inline?browse=MPREb_x').status_code == 200
    bridge = c.app.state.ctx.bridge
    bridge.now_playing = _now_playing_snapshot({
        'videoId': 'v1', 'title': 'One', 'artist': 'Artist X', 'position': 30,
        'duration': 32, 'playlist': 'OLAK5uy_album'})
    status = c.get('/bridge/status').json()['now_playing']
    assert status['position'] == 30 and status['duration'] == 181
    bridge.now_playing = _now_playing_snapshot({
        'videoId': 'v2', 'title': 'Two', 'artist': 'Artist X', 'position': 0,
        'duration': 181, 'playlist': 'OLAK5uy_album'})
    assert c.get('/bridge/status').json()['now_playing']['duration'] == 160
    assert not store.collection.saved_album_ids()
    assert [t['video_id'] for t in store.charts.album_tracks_detail('MPREb_x')] == ['v1','v2']
    assert not store.rec_query.library_keys()


def test_inline_fetch_failure_does_not_show_incidental_library_subset(store):
    c, fc, _iid = _client(store)
    fc._albums.clear()
    store.tracks.upsert_track('v1', 'One', 'Artist X', 'The Album', None, album_browse_id='MPREb_x')
    r = c.get('/album/inline?browse=MPREb_x')
    assert 'The tracklist couldn’t be loaded.' in r.text and 'Try again' in r.text
    assert '<ol' not in r.text


@pytest.mark.parametrize('failed_first', [False, True])
def test_create_playlist_from_album_redirects_to_new_playlist(store, monkeypatch, tmp_path, failed_first):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    c, fc, iid = _client(store)
    if failed_first:
        from yt_playlist.controllers.music_api import MusicAPI
        def unavailable(*args):
            raise RuntimeError('Private provider diagnostic')
        with monkeypatch.context() as fault:
            fault.setattr(MusicAPI, 'create_playlist', unavailable)
            response = c.post('/album/create-playlist', data={'browse_id': 'MPREb_x', 'name': 'My Album Mix'})
            assert response.status_code == 503 and response.content == b''
            assert not fc.created
    r = c.post("/album/create-playlist", data={"browse_id": "MPREb_x", "name": "My Album Mix"})
    assert r.status_code == 200
    new_pl = next(p for p in store.playlists.get_playlists() if p.title == "My Album Mix")
    assert new_pl.created_at > 0
    assert new_pl.thumbnail == "http://t/1.jpg"
    assert r.headers["hx-redirect"] == f"/playlist/{new_pl.id}"
    assert not fc.created and not fc.added
    saved = store.playlists.device_playlist(new_pl.id)
    assert [entry['recording_id'] for entry in saved['entries']] == [
        store.tracks.track_detail(video)['recording_id'] for video in ('v1', 'v2')]


def test_create_playlist_from_album_keeps_confirmed_versions_in_album_order(store):
    client, remote, _ = _client(store)
    remote._albums['MPREb_x']['tracks'][1]['title'] = 'One (live)'
    assert client.get('/album?browse=MPREb_x').status_code == 200
    store.tracks.edit_recording_relationships(
        'v1', 'link', now=20, kind='version_group', other_video='v2')
    assert store.tracks.version_policy()['confirmed_memberships']

    response = client.post('/album/create-playlist',
                           data={'browse_id': 'MPREb_x', 'name': 'Complete album'})

    assert response.status_code == 200
    playlist = next(p for p in store.playlists.get_playlists() if p.title == 'Complete album')
    assert response.headers['hx-redirect'] == f'/playlist/{playlist.id}'
    saved = store.playlists.device_playlist(playlist.id)
    assert [entry['recording_id'] for entry in saved['entries']] == [
        store.tracks.track_detail(video)['recording_id'] for video in ('v1', 'v2')]
    assert not remote.created and not remote.added


def test_unsaved_album_shows_full_live_tracks_not_incidental_library_subset(store):
    """An album that merely shares a track with one of your playlists must still render the FULL
    live-fetched album, not the partial library subset. Regular sync stamps each track's
    album_browse_id, so an unsaved album can have a single incidental library row. That must not
    shadow the real 8-track album."""
    # one incidental library track tagged with this album's browse_id (as playlist sync would)
    store.tracks.upsert_track("v1", "One", "Artist X", "The Album", None, album_browse_id="MPREb_x")
    c, _fc, _iid = _client(store)
    r = c.get("/album?browse=MPREb_x")
    assert r.status_code == 200
    assert "One" in r.text and "Two" in r.text   # BOTH live tracks, not just the incidental one
    assert 'tracks in your library. The album is not saved.' not in r.text
    assert 'aria-label="Save album to library"' in r.text


def _album_bridge(sent, *, connected=True):
    from types import SimpleNamespace

    def send(message, **kwargs):
        sent.append(message)
        return True

    return SimpleNamespace(connected=connected, begin_playback_intent=lambda: len(sent) + 1,
                           playback_intent_current=lambda _: True, send_control=send)


@pytest.mark.parametrize('publish_first', [False, True])
def test_shared_song_keeps_the_played_release_across_publication(store, publish_first):
    from tests.rec.test_listener_affinity import START, _listen
    from tests.rec.test_permanent_taste import DAY, _complete
    from yt_playlist.rec import listener_affinity, listener_appetite, listener_familiarity, listener_fatigue

    client, fc, account = _client(store)
    fc._albums['MPREb_x']['audioPlaylistId'] = 'OLAK5uy_album'
    compilation = _album()['MPREb_x']
    compilation.update(title='Compilation', audioPlaylistId='OLAK5uy_hits')
    compilation['tracks'][1].update(videoId='v3', title='Three')
    fc._albums['MPREb_hits'] = compilation
    sent = []
    client.app.state.ctx.bridge = _album_bridge(sent)
    assert client.get('/album?browse=MPREb_x').status_code == 200
    for day in range(6):
        assert client.post('/album/play', data={'browse_id': 'MPREb_x'}).status_code == 204
        assert sent[-1]['url'].endswith('v=v1&list=OLAK5uy_album')
        key = store.tracks.identity_key_for_video('v1')
        _listen(store, account, key, 'v1', START + day * DAY, 'OLAK5uy_album')
    now = START + 6 * DAY
    if publish_first:
        _complete(store, now)
    assert client.get('/album?browse=MPREb_hits').status_code == 200
    assert {r['release_id'] for r in store.history.listening_window_plays(START, now)} == {'MPREb_x'}
    _complete(store, now + DAY)
    for model in (listener_affinity, listener_appetite, listener_fatigue, listener_familiarity):
        assert set(model.for_listener(store, account, now + DAY)['release']) == {'MPREb_x'}
    known = listener_familiarity.for_listener(store, account, now + DAY)
    assert known['release']['MPREb_x']['days'] == 6
    assert set(known['recording']) == {key}


def test_album_play_requires_connection_and_confirms_exact_queue_separately(store):
    c, fc, _iid = _client(store)
    fc._albums['MPREb_x']['audioPlaylistId'] = 'OLAK5uy_album'
    oid = choice_evidence.issue(store, 'albums', [{'id': 'MPREb_x', 'score': 1}], 0, context={})
    sent = []
    bridge = _album_bridge(sent, connected=False)
    c.app.state.ctx.bridge = bridge
    response = c.post('/album/play', data={'browse_id': 'MPREb_x', 'opportunity_id': oid})
    assert response.status_code == 503 and response.content == b''
    assert 'HX-Trigger' not in response.headers
    assert not sent and store.rec_ledger.evidence().records('response') == []
    bridge.connected = True
    response = c.post('/album/play', data={'browse_id': 'MPREb_x', 'opportunity_id': oid})
    assert response.status_code == 204
    assert json.loads(response.headers['HX-Trigger']) == {'album-play-started': {
        'browse': 'MPREb_x', 'playlist': 'OLAK5uy_album', 'title': 'The Album',
        'artist': 'Artist X', 'thumbnail': 'http://t/1.jpg'}}
    assert sent[0]['url'] == 'https://music.youtube.com/watch?v=v1&list=OLAK5uy_album'
    wait_for_projection(lambda: store.playback_feedback.pending(), 0)
    row = choice_evidence.compile_report(store, 2)['formats']['albums']
    assert row['choices'] == 1 and row['starts'] == 0
    choice_evidence.record_playback(store, {'videoId': 'unrelated', 'playlist': 'other'}, 2)
    assert choice_evidence.compile_report(store, 3)['formats']['albums']['starts'] == 0
    choice_evidence.record_playback(store, {'videoId': 'v1', 'playlist': 'OLAK5uy_album'}, 3)
    choice_evidence.record_playback(store, {'videoId': 'v1', 'playlist': 'OLAK5uy_album'}, 4)
    wait_for_projection(lambda: store.playback_feedback.pending(), 0)
    row = choice_evidence.compile_report(store, 5)['formats']['albums']
    assert row['starts'] == 1 and row['experience'] == 1


def test_successive_deliberate_album_selections_from_one_menu_are_retained(store):
    c, fc, _iid = _client(store)
    fc._albums['MPREb_x']['audioPlaylistId'] = 'OLAK-one'
    fc._albums['MPREb_other'] = {**fc._albums['MPREb_x'], 'audioPlaylistId': 'OLAK-two'}
    oid = choice_evidence.issue(store, 'albums', [
        {'id': 'MPREb_x', 'keys': ['one|artist'], 'score': 1},
        {'id': 'MPREb_other', 'keys': ['two|artist'], 'score': .9}], 0, context={})
    c.app.state.ctx.bridge = _album_bridge([])
    for browse, action, queue in [('MPREb_x', 'first', 'OLAK-one'),
                                  ('MPREb_other', 'second', 'OLAK-two'),
                                  ('MPREb_x', 'third', 'OLAK-one')]:
        for retry in range(2):
            assert c.post('/album/play', data={'browse_id': browse, 'opportunity_id': oid,
                                              'action_id': action}).status_code == 204
        choice_evidence.record_playback(store, {'videoId': 'v1', 'playlist': queue}, 2)
        wait_for_projection(lambda: store.playback_feedback.pending(), 0)
    report = choice_evidence.compile_report(store, 3)['formats']['albums']
    assert report['choices'] == 3 and report['independent_episodes'] == 1
    contexts = store.rec_proposals.get_proposals('choice_interests')['contexts']
    assert {row['option_id'] for row in contexts} == {'MPREb_x', 'MPREb_other'}
    assert sum(row['episode_support'] for row in contexts) == 1
    replay = choice_evidence.replay(store, 3)
    assert len(replay['source_ids']) == 3


@pytest.mark.parametrize('first_report, second_report, second_start', [
    ('exact', 'exact', None),
    ('exact', 'exact', 11),
    ('exact', 'exact', 300),
    ('standalone', 'exact', 300),
    ('browse', 'exact', 11),
    ('browse', 'exact', 300),
    ('exact', 'browse', 300),
    ('browse', 'browse', None),
], ids=['same-queue', 'within-exact-window', 'within-repeat-window', 'standalone-to-exact',
        'browse-to-other-exact-nearby', 'browse-to-other-exact', 'exact-to-other-browse',
        'browse-to-same-exact'])
def test_like_credits_the_verified_album_queue_even_when_the_video_repeats(
        store, first_report, second_report, second_start):
    from yt_playlist.composition import playback_feedback
    from yt_playlist.library import live_plays
    from tests import player_event_support as player_events

    client, remote, account = _client(store)
    first_album, first_queue = 'MPREb_x', 'OLAK5uy_album'
    second_album, second_queue = 'MPREb_other', 'OLAK5uy_other'
    remote._albums[first_album]['audioPlaylistId'] = first_queue
    remote._albums[second_album] = {**remote._albums[first_album], 'audioPlaylistId': second_queue}
    opportunity = choice_evidence.issue(store, 'albums', [
        {'id': first_album, 'keys': ['one|artist x'], 'score': 1},
        {'id': second_album, 'keys': ['one|artist x'], 'score': .9},
    ], 0, context={})
    sent = []
    now = 1
    ctx = client.app.state.ctx
    ctx.now_fn = lambda: now
    ctx.bridge = _album_bridge(sent)

    def select(album, queue, action):
        assert client.post('/album/play', data={'browse_id': album, 'opportunity_id': opportunity,
                                                'action_id': action}).status_code == 204
        assert sent[-1]['url'] == f'https://music.youtube.com/watch?v=v1&list={queue}'
        assert store.rec_ledger.album_playback_context()['at'] == now

    def report(album, queue, at):
        return live_plays.handle_play_event(ctx, {'type': 'play', 'videoId': 'v1', 'title': 'One', 'artist': 'Artist X',
            'albumBrowseId': album, 'playlist': queue, 'brandKnown': True, 'brandId': '',
            'videoVerified': True, 'metadataVerified': True, 'position': 0, 'duration': 180}, at)

    if first_report != 'standalone':
        select(first_album, first_queue, 'first-choice')
    assert report(first_album if first_report != 'standalone' else '',
                  first_queue if first_report == 'exact' else '', 10)
    album, queue, action = first_album, first_queue, 'first-choice'
    expected = [(first_album, 10)] if first_report != 'standalone' else []
    if second_start is not None:
        now = second_start - .25
        album, queue, action = second_album, second_queue, 'second-choice'
        select(album, queue, action)
        assert report(album, queue if second_report == 'exact' else '', second_start)
        expected.append((album, second_start))
    at = second_start or 10
    assert report(album, queue, at + .25)
    assert report(album, queue, at + 5)
    frame = {'kind': 'rate', 'brandKnown': True, 'brandId': '', 'requestedAt': (at + 10) * 1000,
        'href': (f'https://music.youtube.com/watch?v=v1&list={queue}' if second_report == 'exact'
                 else f'https://music.youtube.com/browse/{album}'),
        'url': 'https://music.youtube.com/youtubei/v1/like/like', 'phase': 'settled', 'success': True,
        'httpStatus': 200, 'body': json.dumps({'target': {'videoId': 'v1'}})}
    assert player_events.handle_player_event(ctx, frame, at + 11)
    # Allow a five-second file lock wait and the worker's five-second retry.
    wait_for_projection(lambda: store.playback_feedback.pending(), 0, timeout=15)
    assert store.tracks.item_rating(account, 'v1')['status'] == 'LIKE'
    responses = store.rec_ledger.evidence().records('response')
    assert [(row['option_id'], row['at']) for row in responses if row['kind'] == 'start'] == expected
    assert [(row['details']['choice_action_id'], row['option_id'])
            for row in responses if row['kind'] == 'save'] == [(action, album)]


def test_later_album_selection_cannot_claim_an_earlier_unattributed_play(store):
    from yt_playlist.library import live_plays

    client, remote, _ = _client(store)
    remote._albums['MPREb_x']['audioPlaylistId'] = 'OLAK5uy_album'
    opportunity = choice_evidence.issue(store, 'albums', [{'id': 'MPREb_x', 'score': 1}], 0, context={})
    ctx = client.app.state.ctx
    ctx.now_fn = lambda: 11
    ctx.bridge = _album_bridge([])
    # Native observations cannot supply an application choice. A play captured
    # before the click remains ordinary listening when processed after it.
    queue = store.playback_feedback.queue
    with queue.replaying:
        assert live_plays.handle_play_event(ctx, {'videoId': 'v1', 'title': 'One', 'artist': 'Artist X',
            'playlist': 'OLAK5uy_album', 'brandKnown': True, 'brandId': '', 'videoVerified': True,
            '_album_choice': {'opportunity_id': opportunity, 'browse': 'MPREb_x',
                              'playlist': 'OLAK5uy_album', 'at': 1}}, 10)
        assert client.post('/album/play', data={'browse_id': 'MPREb_x', 'opportunity_id': opportunity}).status_code == 204
    ctx.background_jobs.wake('observation journal')
    wait_for_projection(lambda: store.playback_feedback.pending(), 0)
    responses = store.rec_ledger.evidence().records('response')
    assert not any(row['kind'] in {'start', 'experience'} for row in responses)


@pytest.mark.parametrize('delay', ['before_save', 'after_save'])
def test_socket_album_switch_keeps_both_already_admitted_starts(store, monkeypatch, delay):
    from threading import Event
    from yt_playlist.composition import playback_feedback
    from yt_playlist.library import live_plays
    from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN

    client, remote, account = _client(store)
    first, second = 'MPREb_x', 'MPREb_other'
    remote._albums[first]['audioPlaylistId'] = 'OLAK-first'
    remote._albums[second] = {**remote._albums[first], 'audioPlaylistId': 'OLAK-second'}
    opportunity = choice_evidence.issue(store, 'albums', [
        {'id': first, 'keys': ['one|artist x'], 'score': 1},
        {'id': second, 'keys': ['one|artist x'], 'score': .9}], 0, context={})
    ctx, clock = client.app.state.ctx, [1.]
    ctx.now_fn = lambda: clock[0]
    entered, release = Event(), Event()
    prepare = playback_feedback._prepare
    handle = live_plays.handle_play_event

    def held_save(context, body, at):
        entered.set()
        assert release.wait(15)
        return handle(context, body, at)

    def held_prepare(subject, row):
        if row['kind'] == 'live' and not release.is_set():
            entered.set()
            assert release.wait(15)
        return prepare(subject, row)

    def select(album, action, at):
        clock[0] = at
        response = client.post('/album/play', data={'browse_id': album,
            'opportunity_id': opportunity, 'action_id': action})
        assert response.status_code == 204 and 'HX-Trigger' in response.headers

    def send(socket, album, queue, at, sequence):
        clock[0] = at
        socket.send_json({'type': 'play', 'videoId': 'v1', 'title': 'One', 'artist': 'Artist X',
            'albumBrowseId': album, 'playlist': queue, 'brandKnown': True, 'brandId': '',
            'videoVerified': True, 'metadataVerified': True, 'outputReady': True, 'paused': False,
            'listeningId': 'first' if sequence == 1 else 'second'})
        socket.send_json({'type': 'sensor-health', 'healthy': True,
                          'ytmTabs': sequence, 'respondingTabs': 1})
        wait_for_projection(lambda: (ctx.bridge.sensor_health or {}).get('ytm_tabs'), sequence)

    with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as socket:
        select(first, 'first-choice', 1.)
        wait_for_projection(lambda: store.playback_feedback.pending(), 0, timeout=15)
        if delay == 'before_save':
            monkeypatch.setattr(live_plays, 'handle_play_event', held_save)
        else:
            monkeypatch.setattr(playback_feedback, '_prepare', held_prepare)
        try:
            send(socket, first, 'OLAK-first', 10., 1)
            assert entered.wait(5)
            select(second, 'second-choice', 10.75)
            send(socket, second, 'OLAK-second', 11., 2)
            assert store.rec_ledger.album_playback_context()['browse'] == second
        finally:
            release.set()
    # Disconnect joins both socket writes before checking the projection queue.
    wait_for_projection(lambda: store.playback_feedback.pending(), 0, timeout=15)
    responses = store.rec_ledger.evidence().records('response')
    starts = [(row['option_id'], row['at']) for row in responses if row['kind'] == 'start']
    listens = [dict(row) for row in store.conn.execute(
        'SELECT played_at,browser_listen_id,video_id FROM play_events WHERE account_id=? ORDER BY played_at',
        (account,))]
    assert starts == [(first, 10.), (second, 11.)]
    assert [(row['played_at'], row['browser_listen_id'], row['video_id']) for row in listens] == [
        (10., 'first', 'v1'), (11., 'second', 'v1')]


def test_album_share_uses_full_live_album_not_incidental_library_track(store):
    """An unsaved album with one incidental library track (stamped by playlist sync) must still share
    the FULL live album, not just that one track."""
    store.tracks.upsert_track("v1", "One", "Artist X", "The Album", None, album_browse_id="MPREb_x")
    c, _fc, _iid = _client(store)
    r = c.get("/album/MPREb_x/share.txt")
    assert r.status_code == 200
    assert "https://music.youtube.com/watch?v=v1" in r.text
    assert "https://music.youtube.com/watch?v=v2" in r.text
    assert "attachment" in r.headers["content-disposition"]
    assert r.text.splitlines() == [
        '# TuneConsole album: MPREb_x',
        'https://music.youtube.com/watch?v=v1',
        'https://music.youtube.com/watch?v=v2',
    ]


def test_create_playlist_from_album_requires_browse(store):
    c, _fc, _iid = _client(store)
    r = c.post("/album/create-playlist", data={"browse_id": "", "name": "x"})
    assert r.status_code == 422 and r.headers.get("hx-reswap") == "none"
    assert r.json() == {"validation": "album_required"}
    assert "#toasts" not in r.text and "toast-err" not in r.text


def test_saved_album_folds_in_durations_and_renders_liked_and_plays(store):
    """Saving an album folds its live tracks into the library WITH durations parsed from the YTM
    'M:SS' strings (issue: Length not populated), and the saved table renders the liked heart and
    the Plays column, parity with the playlist view."""
    store.collection.add_saved_album({"browse": "MPREb_x", "title": "The Album", "artist": "Artist X"})
    c, _fc, _iid = _client(store)
    r = c.get("/album?browse=MPREb_x")
    assert r.status_code == 200
    assert "This album has no listed tracks." not in r.text
    assert "3:01" in r.text and "2:40" in r.text          # durations parsed and rendered back as M:SS
    assert "like-btn" in r.text                            # the liked heart toggle
    assert ">Plays<" in r.text                             # the Plays column header
    assert 'aria-label="Remove album from library" aria-pressed="true"' in r.text
    assert '/collection/save-album' not in r.text
    assert 'hx-post="/collection/unsave-album"' not in r.text
    assert f'<a class="ptitle" href="/track/recording/{store.tracks.track_detail("v1")["recording_id"]}"' in r.text
    assert f'class="alink" href="/artist?artist_id={store.artists.resolve("Artist X")}"' in r.text
    # the folded-in tracks actually carry the parsed duration (seconds), not None
    assert {t["title"]: t["duration"] for t in store.charts.album_tracks_detail("MPREb_x")} \
        == {"One": 181, "Two": 160}


@pytest.mark.parametrize('connected', [True, False])
def test_owning_one_file_does_not_shorten_a_youtube_album(store, connected):
    from yt_playlist.composition.music_api_composition import music_api
    from yt_playlist.core.music_api_contract import PlayMusic
    from yt_playlist.repos import album_tracklists

    release = {'title': 'Whole Album', 'artists': [{'name': 'Artist Y'}], 'trackCount': 3,
               'audioPlaylistId': 'OLAK', 'tracks': [
                   {'videoId': video, 'title': title, 'artists': [{'name': 'Artist Y'}]}
                   for video, title in (('w1', 'First Song'), ('w2', 'Second Song'), ('w3', 'Third Song'))]}
    client, remote, _ = _client(store)
    owned = store.tracks.upsert_track('w1', 'First Song', 'Artist Y', 'Whole Album', 100,
                                      album_browse_id='MPREb_whole')
    for video, title in (('w2', 'Second Song'), ('w3', 'Third Song')):
        store.tracks.upsert_track(video, title, 'Artist Y', 'Whole Album', 100, album_browse_id='MPREb_whole')
    album = store.collection.album_id('MPREb_whole')
    # What a local-library scan left behind when the YouTube list was never fetched.
    with store.conn:
        store.conn.execute("INSERT INTO album_provider_ids(album_id,provider,provider_id,is_primary) "
                           "VALUES (?,'local','local-whole',1)", (album,))
        listing = album_tracklists.begin(store.conn, album, 'local-whole', provider='local',
                                         expected_count=1, fetched_at=1.0)
        album_tracklists.occurrence(store.conn, listing, entry_id=owned, position=0)
        album_tracklists.finish(store.conn, listing, complete=True)
    remote._albums = {'MPREb_whole': release} if connected else {}

    assert not store.collection.has_published_album_tracklist('MPREb_whole')
    html = client.get('/album?browse=MPREb_whole').text

    assert all(title in html for title in ('First Song', 'Second Song', 'Third Song'))
    assert store.collection.has_published_album_tracklist('MPREb_whole') == connected
    queue = music_api(client.app.state.ctx).queue(PlayMusic(kind='album', id=album))
    assert len(queue) == (3 if connected else 1)
