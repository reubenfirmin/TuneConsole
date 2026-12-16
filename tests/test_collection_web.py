"""Account-scoped album controls, committed reads, and quiet recovery on failure."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from fastapi.testclient import TestClient
import pytest

from yt_playlist.core.config import AccountConfig
from yt_playlist.web.app import create_app
from tests.conftest import FakeClient
from tests.home_fixture_support import without_metadata_providers
from tests.store_fixture_support import _file_consumer_store, bounded_consumer_schema
from tests.web_support import _client


class AlbumClient(FakeClient):
    """FakeClient that can resolve + rate an album. Pass album={} to simulate a bad album."""
    def __init__(self, album=None, **kw):
        super().__init__(**kw)
        self.rated = []
        self._album = {"audioPlaylistId": "PLAUDIO", "title": "The Album", "type": "Album",
                       "artists": [{"name": "Artist X"}], "year": "2001", "thumbnails": []} \
            if album is None else album

    def get_album(self, browse_id):
        return self._album

    def rate_playlist(self, playlist_id, rating):
        self.rated.append((playlist_id, rating))




def _confirmed(r):
    return r.status_code == 200 and 'hx-refresh' not in r.headers and r.json()['outcome'] == 'confirmed'


def test_artists_page_includes_saved_albums_without_playlists(store):
    store.collection.add_saved_album({"browse": "B1", "title": "The Album", "artist": "Album artist"})
    store.tracks.upsert_track("v1", "Album song", "Album artist", "The Album", 200, album_browse_id="B1")
    client = _client(store, lambda: {})

    response = client.get("/artists")
    assert response.status_code == 200
    assert "<h1>Artists</h1>" in response.text
    artist, = response.context["artists"]
    assert (artist["artist"], artist["songs"], artist["n_albums"], artist["n_pls"]) == (
        "Album artist", 1, 1, 0)
    assert f'/artist?artist_id={artist["artist_id"]}' in response.text


@pytest.mark.parametrize('headers,content_type', [({}, 'text/html'),
    ({'HX-Request': 'true'}, None), ({'Accept': 'application/json'}, 'application/json')])
def test_artists_read_deadline_defers_without_background_error(store, monkeypatch, caplog, headers, content_type):
    from unittest.mock import Mock

    from yt_playlist.core.activity import check_stopping, work_budget

    def exhausted(**_options):
        with work_budget(0):
            check_stopping()

    app = create_app(store, lambda: {}, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        with monkeypatch.context() as patch:
            patch.setattr(store.collection, 'collection_artists', exhausted)
            def forbidden():
                pytest.fail('Recovery template tried another database-backed helper')
            for helper in ('storage_maintenance_status', 'initial_setup_pending',
                           'early_adopter_notice', 'player_tour_dismissed',
                           'has_multiple_identities'):
                patch.setitem(app.state.ctx.templates.env.globals, helper, forbidden)
            # These read environment settings or model files, not the database.
            # Keep their real behavior available in the recovery document.
            pure_helpers = {name: Mock(wraps=app.state.ctx.templates.env.globals[name])
                            for name in ('audio_vibes_enabled',)}
            for name, helper in pure_helpers.items():
                patch.setitem(app.state.ctx.templates.env.globals, name, helper)
            response = client.get('/artists', headers=headers)
            for helper in pure_helpers.values():
                assert helper.called == (content_type == 'text/html')
        assert response.status_code == 503
        assert response.headers['Retry-After'] == '2'
        assert response.headers['X-Read-Pending'] == 'true'
        assert response.headers['Cache-Control'] == 'no-store'
        if content_type == 'text/html':
            assert 'Loading your library' in response.text
            assert 'id="app-page"' in response.text
            assert '/static/app-shell.js' in response.text
            assert 'read-recovery' in response.text
        elif content_type == 'application/json':
            assert response.json() == {'pending': True}
        else:
            assert response.content == b''
        assert 'time limit' not in response.text
        assert 'Background preparation' not in response.text
        warnings = [record for record in caplog.records
                    if record.name == 'yt_playlist.web.app' and 'Request budget exceeded' in record.message]
        assert len(warnings) == 1
        assert 'GET /artists' in warnings[0].message
        assert warnings[0].exc_info is None
        assert client.get('/artists').status_code == 200
        assert client.get('/storage-maintenance/status').status_code == 200


@pytest.fixture
def deadline_library(tmp_path):
    # Keep instrumented handle admission, the actual SQL interrupt and a fresh
    # private reader. This fixture does not replace the timeout/cancellation
    # behavior checked below.
    with bounded_consumer_schema((('house', 'House'),)) as schema:
        with _file_consumer_store(tmp_path, schema) as store:
            yield store


def test_saved_album_listing_and_owners_read_while_writer_is_held(
        deadline_library, monkeypatch, without_metadata_providers):
    from yt_playlist.repos.collection import CollectionRepo

    store = deadline_library
    owner = store.accounts.upsert_account('Album owner', None, True)
    album = {'browse': 'MPRE_saved', 'title': 'Saved album', 'artist': 'Artist'}
    store.collection.add_saved_album(album, account_id=owner)
    reads_finished = Event()
    owners = CollectionRepo.saved_album_owners

    def observe_owners(repo, *args, **kwargs):
        rows = owners(repo, *args, **kwargs)
        reads_finished.set()
        return rows

    monkeypatch.setattr(CollectionRepo, 'saved_album_owners', observe_owners)
    app = create_app(store, lambda: {}, background_work=False)
    with (TestClient(app, base_url='http://127.0.0.1') as client,
          ThreadPoolExecutor(1) as worker):
        with store._lock, store.conn:
            store.conn.execute('UPDATE albums SET title=? WHERE title=?', ('Uncommitted', album['title']))
            response_future = worker.submit(client.get, '/albums?view=saved')
            completed_while_locked = reads_finished.wait(2)
            store.conn.rollback()
        response = response_future.result(timeout=3)
    assert completed_while_locked, 'Saved albums and owners waited for the shared writer'
    assert response.status_code == 200
    assert [(row['browse'], row['title']) for row in response.context['saved']] == [
        (album['browse'], album['title'])]
    assert response.context['saved_owners']['MPRE_saved'][0]['account_id'] == owner
    assert f'"account_id": {owner}' in response.text


@pytest.fixture
def deadline_routes(monkeypatch, without_metadata_providers):
    from fastapi import APIRouter
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, home_board
    from yt_playlist.web.routes.home_views import HomeViews

    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [
        app_update.build(ctx), home_board.build(ctx, HomeViews(ctx))])
    monkeypatch.setattr(webapp, 'build_bridge_route', lambda ctx: APIRouter())


def test_home_card_deadline_preserves_the_board_and_recovers(deadline_library, deadline_routes,
                                                            monkeypatch, caplog):
    from yt_playlist.core import sqlite as sqlite3
    from tests.home_fixture_support import publish_menu, returning_listener
    from yt_playlist.core.activity import work_budget
    from yt_playlist.web.routes.home_views import HomeViews

    store = deadline_library
    store.accounts.upsert_account('main', None, True)
    returning_listener(store, 'mixes', now=1000)
    publish_menu(store, now=1000)
    original = HomeViews.card_context
    connections = []
    expire = False

    def context(views, request, now, **options):
        if expire:
            with views.store.read_view() as reader:
                connections.append(reader.conn)
                with work_budget(.005):
                    reader.conn.execute('WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL '
                        'SELECT x+1 FROM n WHERE x<100000000) SELECT SUM(x) FROM n').fetchone()
        return original(views, request, now, **options)

    monkeypatch.setattr(HomeViews, 'card_context', context)
    with TestClient(create_app(store, lambda: {}, now_fn=lambda: 1000, background_work=False)) as client:
        baseline = client.get('/home/cards', headers={'HX-Request': 'true'})
        assert baseline.status_code == 200 and 'id="gen-wheelhouse"' in baseline.text
        expire = True
        deferred = client.get('/home/cards', headers={'HX-Request': 'true'})
        assert deferred.status_code == 503 and deferred.content == b''
        assert deferred.headers['X-Read-Pending'] == 'true'
        assert not any(record.exc_info for record in caplog.records)
        with pytest.raises(sqlite3.ProgrammingError, match='closed'):
            connections[0].execute('SELECT 1')
        expire = False
        recovered = client.get('/home/cards', headers={'HX-Request': 'true'})
        assert recovered.status_code == 200 and 'id="gen-wheelhouse"' in recovered.text


def test_save_album_likes_and_returns_confirmed_state_without_refresh(store):
    iid = store.accounts.upsert_account("main", None, True)
    fc = AlbumClient()
    c = _client(store, lambda: {iid: fc})

    r = c.post("/collection/save-album", data={"browse_id": "MPREb_x"})
    assert _confirmed(r) and r.json()['saved'] is True
    assert any(a["browse"] == "MPREb_x" for a in store.collection.get_saved_albums())   # mirrored locally
    assert fc.rated == [("PLAUDIO", "LIKE")]                                  # liked on YouTube


def test_unsave_album_unlikes_and_returns_confirmed_state_without_refresh(store):
    iid = store.accounts.upsert_account("main", None, True)
    store.collection.add_saved_album({"browse": "MPREb_x", "title": "The Album", "artist": "Artist X",
                           "year": "2001", "thumbnail": ""},account_id=iid)
    fc = AlbumClient()
    c = _client(store, lambda: {iid: fc})

    r = c.post("/collection/unsave-album", data={"browse_id": "MPREb_x"})
    assert _confirmed(r) and r.json()['saved'] is False
    assert all(a["browse"] != "MPREb_x" for a in store.collection.get_saved_albums())
    assert fc.rated == [("PLAUDIO", "INDIFFERENT")]


def test_unsave_targets_unique_non_main_owner_and_carries_owner_in_both_views(store):
    main = store.accounts.upsert_account("Main", None, True)
    other = store.accounts.upsert_account("Other", "other", False)
    store.collection.add_saved_album({"browse": "B", "title": "Album", "artist": "Artist X"}, account_id=other)
    clients = {main: AlbumClient(), other: AlbumClient()}
    c = _client(store, lambda: clients)
    for path in ("/albums?view=saved", "/artist?name=Artist%20X"):
        html = c.get(path).text
        assert 'Unsave album</h3>' not in html
        assert "Other" in html
    response = c.post("/collection/unsave-album", data={"browse_id": "B"})
    assert _confirmed(response)
    assert clients[main].rated == []
    assert clients[other].rated == [("PLAUDIO", "INDIFFERENT")]
    assert store.collection.get_saved_albums(account_id=other) == []


@pytest.mark.parametrize('pin_accounts', [False, True])
def test_one_unsave_removes_all_album_memberships_without_a_dialog(store, pin_accounts):
    main = store.accounts.upsert_account("Main", None, True)
    other = store.accounts.upsert_account("Other", "other", False)
    for owner in (main, other):
        store.collection.add_saved_album({"browse": "B", "title": "Album", "artist": "Artist X"}, account_id=owner)
    clients = {main: AlbumClient(), other: AlbumClient()}
    c = _client(store, lambda: clients)
    html = c.get("/albums?view=saved").text
    assert '"label": "Main"' in html and '"label": "Other"' in html
    assert 'Unsave album</h3>' not in html and 'Unsave from ' not in html
    data = {'browse_id': 'B'}
    if pin_accounts:
        data['identity_id'] = [main, other]
    response = c.post('/collection/unsave-album', data=data)
    assert _confirmed(response) and response.json()['saved'] is False
    assert response.json()['owners'] == []
    assert all(client.rated == [('PLAUDIO', 'INDIFFERENT')] for client in clients.values())
    assert store.collection.get_saved_albums() == []


@pytest.mark.parametrize('failure', ['unavailable', 'rejected', 'uncertain'])
def test_unsave_keeps_completed_removals_and_continues_after_an_account_failure(store, failure):
    main = store.accounts.upsert_account('Main', None, True)
    other = store.accounts.upsert_account('Other', 'other', False)
    for owner in (main, other):
        store.collection.add_saved_album({'browse': 'B', 'title': 'Album'}, account_id=owner)
    failed, completed = AlbumClient(), AlbumClient()
    clients = {other: completed}
    if failure != 'unavailable':
        clients[main] = failed

        def fail(playlist, rating):
            failed.rated.append((playlist, rating))
            if failure == 'uncertain':
                raise TimeoutError('Reply lost')
            return False

        failed.rate_playlist = fail
    client = _client(store, lambda: clients)
    response = client.post('/collection/unsave-album',
                           data={'browse_id': 'B', 'identity_id': [main, other]})
    assert response.status_code == (202 if failure == 'uncertain' else 422)
    assert completed.rated == [('PLAUDIO', 'INDIFFERENT')]
    assert [owner['account_id'] for owner in store.collection.saved_album_owners('B')['B']] == [main]
    # A completed target stays complete after disconnection; readback never
    # repeats the mutation or substitutes a new main account.
    del clients[other]
    checked = client.get('/collection/album-state',
                         params={'browse_id': 'B', 'saved': 'false', 'identity_id': other})
    assert checked.json()['outcome'] == 'confirmed'
    assert checked.json()['saved'] is True
    assert completed.rated == [('PLAUDIO', 'INDIFFERENT')]


def test_uncertain_removal_is_not_reported_as_rejected_when_another_account_rejects(store):
    main = store.accounts.upsert_account('Main', None, True)
    other = store.accounts.upsert_account('Other', 'other', False)
    for owner in (main, other):
        store.collection.add_saved_album({'browse': 'B', 'title': 'Album'}, account_id=owner)
    rejected, uncertain = AlbumClient(), AlbumClient()
    rejected.rate_playlist = lambda *args: False

    def lost_reply(playlist, rating):
        uncertain.rated.append((playlist, rating))
        raise TimeoutError('Reply lost after dispatch')

    uncertain.rate_playlist = lost_reply
    client = _client(store, lambda: {main: rejected, other: uncertain})
    response = client.post('/collection/unsave-album', data={'browse_id': 'B'})
    assert response.status_code == 202 and response.json()['outcome'] == 'pending'
    assert uncertain.rated == [('PLAUDIO', 'INDIFFERENT')]
    assert len(store.collection.saved_album_owners('B')['B']) == 2


@pytest.mark.parametrize("owner_state", ["unavailable", "inactive"])
def test_unavailable_album_owner_never_falls_back_to_main(store, owner_state):
    main = store.accounts.upsert_account("Main", None, True)
    other = store.accounts.upsert_account("Other", "other", False)
    store.collection.add_saved_album({"browse": "B", "title": "Album"}, account_id=other)
    clients = {main: AlbumClient()}
    if owner_state == "inactive":
        store.accounts.replace_accounts([AccountConfig("Main", None, True, main)])
        clients[other] = AlbumClient()
    c = _client(store, lambda: clients)
    response = c.post("/collection/unsave-album", data={"browse_id": "B", "identity_id": other})
    assert response.status_code == 422 and response.json()['outcome'] == 'rejected'
    assert all(client.rated == [] for client in clients.values())
    assert [a['browse'] for a in store.collection.get_saved_albums(account_id=other)] == ['B']
    assert store.collection.saved_album_owners('B')['B'][0]['account_id'] == other


def test_album_unsave_rejects_non_owner_and_unknown_legacy_ownership(store):
    main = store.accounts.upsert_account("Main", None, True)
    other = store.accounts.upsert_account("Other", "other", False)
    store.collection.add_saved_album({"browse": "owned", "title": "Owned"}, account_id=other)
    store.collection.add_saved_album({"browse": "legacy", "title": "Legacy"})
    clients = {main: AlbumClient(), other: AlbumClient()}
    c = _client(store, lambda: clients)
    for data in ({"browse_id": "owned", "identity_id": main}, {"browse_id": "legacy"},
                 {"browse_id": "legacy", "identity_id": main}, {"browse_id": "owned", "identity_id": "bad"}):
        assert c.post("/collection/unsave-album", data=data).status_code == 422
    assert all(client.rated == [] for client in clients.values())
    assert store.collection.saved_album_ids() == {'owned', 'legacy'}


def test_save_album_without_id_rejects_quietly(store):
    iid = store.accounts.upsert_account("main", None, True)
    c = _client(store, lambda: {iid: AlbumClient()})
    r = c.post("/collection/save-album", data={})
    assert r.status_code == 422
    assert r.json() == {'outcome': 'rejected'}
    assert store.collection.get_saved_albums() == []


def test_save_album_client_error_rejects_without_global_alert(store):
    iid = store.accounts.upsert_account("main", None, True)
    fc = AlbumClient(album={})                       # no audioPlaylistId -> ValueError path
    c = _client(store, lambda: {iid: fc})
    r = c.post("/collection/save-album", data={"browse_id": "X"})
    assert r.status_code == 422
    assert r.json()['outcome'] == 'rejected' and r.json()['saved'] is False
    assert store.collection.get_saved_albums() == []           # nothing saved on failure
    assert fc.rated == []


@pytest.mark.parametrize('ack', [False, {'status': 'STATUS_FAILED'}, {'status': 'STATUS_ERROR'}])
@pytest.mark.parametrize('saved', [False, True])
def test_rejected_album_change_preserves_account_memberships(store, ack, saved):
    main = store.accounts.upsert_account('Main', None, True)
    other = store.accounts.upsert_account('Other', 'other', False)
    for owner in ([other] if saved else [main, other]):
        store.collection.add_saved_album({'browse': 'B', 'title': 'Album'}, account_id=owner)

    class Rejected(AlbumClient):
        def rate_playlist(self, playlist_id, rating):
            super().rate_playlist(playlist_id, rating)
            return ack

    fc = Rejected()
    client = _client(store, lambda: {main: fc, other: AlbumClient()})
    before = store.collection.saved_album_owners('B')
    response = client.post('/collection/' + ('save-album' if saved else 'unsave-album'),
                           data={'browse_id': 'B', 'identity_id': main})
    assert response.status_code == 422
    assert response.json()['outcome'] == 'rejected'
    assert 'hx-refresh' not in response.headers
    assert store.collection.saved_album_owners('B') == before
    assert fc.rated == [('PLAUDIO', 'LIKE' if saved else 'INDIFFERENT')]


@pytest.mark.parametrize('ack', [None, True, {}, {'status': 'STATUS_SUCCEEDED'}])
def test_manual_and_import_album_saves_share_confirmation_and_metadata(store, ack):
    from yt_playlist.library.spotify_library import _save_album

    iid = store.accounts.upsert_account('Main', None, True)

    class Confirmed(AlbumClient):
        def rate_playlist(self, playlist_id, rating):
            super().rate_playlist(playlist_id, rating)
            return ack

    fc = Confirmed()
    client = _client(store, lambda: {iid: fc})
    assert _confirmed(client.post('/collection/save-album', data={'browse_id': 'B'}))
    manual = store.collection.get_saved_albums(account_id=iid)
    assert _confirmed(client.post('/collection/unsave-album', data={'browse_id': 'B'}))
    assert store.collection.get_saved_albums(account_id=iid) == []
    _save_album(store, fc, {'browse_id': 'B', 'title': 'Fallback'}, iid)
    assert store.collection.get_saved_albums(account_id=iid) == manual


@pytest.mark.parametrize('ack', [False, {'status': 'STATUS_FAILED'}])
def test_import_album_rejection_does_not_publish_membership(store, ack):
    from yt_playlist.library.spotify_library import _save_album

    iid = store.accounts.upsert_account('Main', None, True)
    fc = AlbumClient()
    fc.rate_playlist = lambda *args: ack
    with pytest.raises(ValueError, match='did not confirm'):
        _save_album(store, fc, {'browse_id': 'B', 'title': 'Fallback'}, iid)
    assert store.collection.get_saved_albums(account_id=iid) == []


@pytest.mark.parametrize('saved', [True, False])
def test_unconfirmed_album_write_is_read_back_on_original_account_without_replay(store, saved):
    main = store.accounts.upsert_account('Main', None, True)
    other = store.accounts.upsert_account('Other', 'other', False)
    if not saved:
        store.collection.add_saved_album({'browse': 'B', 'title': 'Album'}, account_id=main)
    fc = AlbumClient()
    fc._album['likeStatus'] = 'INDIFFERENT' if saved else 'LIKE'

    def lost_reply(playlist, rating):
        fc.rated.append((playlist, rating))
        raise TimeoutError('Reply lost after dispatch')

    fc.rate_playlist = lost_reply
    clients = {main: fc, other: AlbumClient()}
    client = _client(store, lambda: clients)
    prepared = client.get('/collection/album-state?browse_id=B')
    assert prepared.json()['account_id'] == main
    assert prepared.headers['cache-control'] == 'no-store'
    store.accounts.upsert_account('Main', None, False)
    store.accounts.upsert_account('Other', 'other', True)
    response = client.post('/collection/' + ('save-album' if saved else 'unsave-album'),
                           data={'browse_id': 'B', 'identity_id': main})
    assert response.status_code == 202 and response.json()['outcome'] == 'pending'
    params = dict(browse_id='B', saved=str(saved).lower(), identity_id=main)
    # An old/opposite provider value cannot confirm a still-running mutation.
    assert client.get('/collection/album-state', params=params).json()['outcome'] == 'pending'
    assert ('B' in store.collection.saved_album_ids()) != saved
    del clients[main]
    assert client.get('/collection/album-state', params=params).json()['outcome'] == 'pending'
    assert clients[other].rated == []
    clients[main] = fc
    fc._album['likeStatus'] = 'LIKE' if saved else 'INDIFFERENT'
    confirmed = client.get('/collection/album-state', params=params).json()
    assert confirmed['outcome'] == 'confirmed' and confirmed['saved'] is saved
    assert ('B' in store.collection.saved_album_ids()) is saved
    assert fc.rated == [('PLAUDIO', 'LIKE' if saved else 'INDIFFERENT')]
    assert clients[other].rated == []
