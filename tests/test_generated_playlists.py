"""Generated proto-playlists: the two dated, saveable lanes on Home.

Covers generated-playlist creation and learning provenance. Generated sources
do not supply track-level taste evidence until explicit adoption; membership
must never suppress a track that remains eligible for recommendations.
"""
import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest


from yt_playlist.util.matching import identity_key
from yt_playlist.library import generated_acquisition as playlist_generated
from yt_playlist.rec import rec_params
from tests.conftest import FakeClient
from tests.playlist_fixture_support import remote_catalog
from tests.test_playlist_mirroring import settle_mirror
from tests.home_fixture_support import home_routes_only, returning_listener, without_metadata_providers
from tests.onboarding_support import publish_live_mix_inputs
from tests.store_fixture_support import (
    _file_consumer_store, bounded_consumer_schema, mock_snapshot_coordinator, native_sql_calls)
from tests.web_support import make_client


def _client(store, provider):
    return make_client(store, provider, background_work=False)


@pytest.fixture(autouse=True)
def _close_generated_clients(monkeypatch, store):
    from yt_playlist.web.app_lifecycle import drain_application
    original = _client
    clients = []

    def create(*args):
        client = original(*args)
        clients.append(client)
        return client

    monkeypatch.setattr(__name__ + '._client', create)
    yield
    for client in reversed(clients):
        ctx = client.app.state.ctx
        if ctx.work.closing_reason != 'shutdown':
            asyncio.run(drain_application(ctx, threading.Event(), threading.RLock(),
                SimpleNamespace(stop=lambda: None), [], timeout=10))
            client.app.state.local_music.stop_identification_retry()
        client.close()


def _mirror_on_worker(client, store, playlist, clients):
    def run():
        for _ in range(10):
            result = store.youtube.reconcile_mirror(playlist, clients)
            if result == 'confirmed':
                return result
        return result
    assert client.app.state.ctx.work.start_worker(run).result(10) == 'confirmed'


def _seed_generated(store, iid, n=3):
    """A generated-group playlist of n tracks (unplayed). Returns (pid, ytm, track identity_keys)."""
    pid = store.playlists.upsert_playlist(iid, "PLG", "Gen - June 21 2026", n, "h", 1.0)
    tids = [store.tracks.upsert_track(f"g{i}", f"G{i}", "GenArt", None, None, 1) for i in range(n)]
    store.playlists.set_playlist_tracks(pid, tids)
    store.playlists.set_playlist_group("PLG", "Generated")
    store.playlists.mark_generated_playlist('PLG')
    return pid, "PLG", {identity_key(f"G{i}", "GenArt") for i in range(n)}


def test_generated_excluded_until_promoted(store):
    iid = store.accounts.upsert_account("main", None, True)
    pid, ytm, gkeys = _seed_generated(store, iid, n=2)
    dao = store.rec_eligibility

    assert dao.excluded_playlist_ids() == {pid}                 # quarantined while "Generated"

    # Playing it does NOT graduate it. Adoption is an explicit act, not a side effect of listening.
    for _ in range(5):
        store.history.record_history_plays(iid, 1.0, list(gkeys), source_timezone="UTC")
    assert dao.excluded_playlist_ids() == {pid}                 # still quarantined despite heavy plays

    store.playlists.set_playlist_group(ytm, "Faves")
    assert dao.excluded_playlist_ids() == {pid}                # organization never adopts
    store.playlists.adopt_generated_playlist(ytm)
    assert dao.excluded_playlist_ids() == set()

    store.playlists.set_playlist_group(ytm, "Generated")                  # back into quarantine
    assert dao.excluded_playlist_ids() == set()                 # moving groups cannot revoke adoption


def test_generated_tracks_in_no_basket_until_promoted(store):
    iid = store.accounts.upsert_account("main", None, True)
    _pid, ytm, gkeys = _seed_generated(store, iid, n=3)
    dao = store.rec_evidence

    for _ in range(2):
        store.history.record_history_plays(iid, 1.0, list(gkeys), source_timezone="UTC")
    keys = {k for b in dao.rec_baskets() for k in b}
    assert not (keys & gkeys)                                   # ...generated songs pollute no basket

    store.playlists.set_playlist_group(ytm, "Faves")                     # promote it into the collection
    store.playlists.adopt_generated_playlist(ytm)
    keys2 = {k for b in dao.rec_baskets() for k in b}
    assert gkeys & keys2                                        # ...so they rejoin the signal


def test_generate_endpoint_creates_and_groups(store):
    iid = store.accounts.upsert_account("main", None, True)
    fc = FakeClient()
    c = _client(store, lambda: {iid: fc})
    tracks = json.dumps([{"video_id": "v1", "title": "S1", "artist": "A", "album": "", "thumbnail": ""},
                         {"video_id": "v2", "title": "S2", "artist": "A", "album": "",
                          "thumbnail": "https://example.com/second-song.jpg"}])
    fc._catalog.update(remote_catalog(json.loads(tracks)))

    r = c.post("/home/generate", data={"name": "More in your wheelhouse - June 21 2026", "tracks": tracks})

    assert r.status_code == 200
    saved, = store.playlists.get_playlists()
    assert not fc.created  # Saving never waits for native publication.
    _mirror_on_worker(c, store, saved.id, {iid: fc})
    assert len(fc.created) == 1
    remote = fc.created[0][0]
    assert fc.added == [(remote, ['v1', 'v2'])]
    saved, = store.playlists.get_playlists()
    assert saved.provider_playlist_id == remote
    assert store.playlists.get_playlist_groups().get(saved.playlist_scope_id) == "Generated"
    assert [row['video_id'] for row in store.charts.playlist_tracks_detail(saved.id)] == ['v1', 'v2']
    assert f'data-generated-playlist="{saved.id}"' in r.text
    assert f'window.location.assign("/playlist/{saved.id}")' in r.text
    assert saved.title == "More in your wheelhouse - June 21 2026" and saved.track_count == 2
    assert saved.created_at == 1.0
    assert saved.thumbnail == "https://example.com/second-song.jpg"


def test_mix_card_native_launch_names_first_saved_song(store):
    """A complete playlist must also tell YouTube which song to start with."""
    iid = store.accounts.upsert_account('main', None, True)
    provider = FakeClient()
    tracks = [{'video_id': 'v1', 'title': 'S1', 'artist': 'A'},
              {'video_id': 'v2', 'title': 'S2', 'artist': 'A'}]
    provider._catalog.update(remote_catalog(tracks))
    client = _client(store, lambda: {iid: provider})

    response = client.post('/home/generate', data={
        'name': 'Mix', 'tracks': json.dumps(tracks), 'mix_card': '1', 'launch_id': 'first-song-launch',
    }, headers={'HX-Request': 'true'})

    assert response.status_code == 200
    saved, = store.playlists.get_playlists()
    assert [row['video_id'] for row in store.charts.playlist_tracks_detail(saved.id)] == ['v1', 'v2']
    assert [entry['videoId'] for entry in response.json()['entries']] == ['v1', 'v2']
    assert response.json()['entries'][0]['playlistId'] == saved.id
    assert not provider.created
    recovered = client.post('/home/generate/reconcile', data={'launch_id': 'first-song-launch'})
    assert recovered.json() == response.json()


def test_mix_card_saves_complete_order_before_rejected_native_create(store, monkeypatch):
    """Keep the chosen queue saved until the account can create its native mirror."""

    class RejectedCreate(FakeClient):
        def create_playlist(self, title, description, *, video_ids=None):
            error = OSError('account unavailable')
            error.response = SimpleNamespace(status_code=401)
            raise error

    account = store.accounts.upsert_account('main', None, True)
    provider = RejectedCreate()
    tracks = [{'video_id': 'v1', 'title': 'S1', 'artist': 'A'},
              {'video_id': 'v2', 'title': 'S2', 'artist': 'A'}]
    provider._catalog.update(remote_catalog(tracks))
    client = _client(store, lambda: {account: provider})

    response = client.post('/home/generate', data={
        'name': 'Unavailable account mix', 'tracks': json.dumps(tracks),
        'mix_card': '1', 'launch_id': 'account-unavailable',
    }, headers={'HX-Request': 'true'})

    saved, = store.playlists.get_playlists()
    assert response.status_code == 200
    assert [row['video_id'] for row in store.charts.playlist_tracks_detail(saved.id)] == ['v1', 'v2']
    assert response.headers['X-Mix-Playback'] == '1'
    assert [entry['videoId'] for entry in response.json()['entries']] == ['v1', 'v2']
    with pytest.raises(OSError, match='account unavailable'):
        client.app.state.ctx.work.start_worker(store.youtube.reconcile_mirror,
            args=(saved.id, {account: provider})).result(5)
    monkeypatch.setattr(provider, 'create_playlist',
                        lambda title, description: FakeClient.create_playlist(provider, title, description))
    _mirror_on_worker(client, store, saved.id, {account: provider})
    assert client.post('/home/generate/reconcile', data={'launch_id': 'account-unavailable'}).json() == response.json()
    assert len(provider.created) == 1 and provider.added == [('PL_NEW_0', ['v1', 'v2'])]


def test_mix_launch_returns_order_before_full_youtube_readback_without_second_write(store, monkeypatch):
    """Delayed indexing does not gate playback or duplicate the complete queue."""
    class DelayedReadback(FakeClient):
        stale_reads = 3

        def get_playlist(self, playlistId, limit=100):
            detail = super().get_playlist(playlistId, limit)
            if self.added and self.stale_reads:
                self.stale_reads -= 1
                return {**detail, 'tracks': [], 'trackCount': 0}
            return detail

    account = store.accounts.upsert_account('main', None, True)
    provider = DelayedReadback()
    tracks = [{'video_id': 'v1', 'title': 'S1', 'artist': 'A'},
              {'video_id': 'v2', 'title': 'S2', 'artist': 'A'}]
    provider._catalog.update(remote_catalog(tracks))
    client = _client(store, lambda: {account: provider})
    outcomes = []
    reconcile = store.youtube.reconcile_mirror

    def tracked_reconcile(*args, **kwargs):
        outcome = reconcile(*args, **kwargs)
        outcomes.append((outcome, kwargs.get('observe_only', False)))
        return outcome

    monkeypatch.setattr(store.youtube, 'reconcile_mirror', tracked_reconcile)

    response = client.post('/home/generate', data={
        'name': 'Delayed mix', 'tracks': json.dumps(tracks), 'mix_card': '1',
        'launch_id': 'delayed-readback',
    }, headers={'HX-Request': 'true'})

    assert response.status_code == 200
    saved, = store.playlists.get_playlists()
    assert not outcomes and not provider.created
    assert [entry['videoId'] for entry in response.json()['entries']] == ['v1', 'v2']
    _mirror_on_worker(client, store, saved.id, {account: provider})
    saved = store.playlists.get_playlist(saved.id)
    assert provider.created and len(provider.created) == 1
    assert provider.added == [(saved.provider_playlist_id, ['v1', 'v2'])]
    assert outcomes[-1] == ('confirmed', False)
    assert outcomes[:-1] and all(outcome == ('pending_update', False) for outcome in outcomes[:-1])
    assert [row['video_id'] for row in store.charts.playlist_tracks_detail(saved.id)] == ['v1', 'v2']
    assert client.post('/home/generate/reconcile', data={
        'launch_id': 'delayed-readback'}).json() == response.json()


def test_mix_launch_keeps_new_mirror_after_transient_not_found_read(store):
    class DelayedIndex(FakeClient):
        unreadable = True

        def get_playlist(self, playlistId, limit=100):
            if self.created and self.unreadable:
                self.unreadable = False
                error = OSError('new playlist is not indexed yet')
                error.response = SimpleNamespace(status_code=404)
                raise error
            return super().get_playlist(playlistId, limit)

    account = store.accounts.upsert_account('main', None, True)
    provider = DelayedIndex()
    tracks = [{'video_id': 'v1', 'title': 'S1', 'artist': 'A'},
              {'video_id': 'v2', 'title': 'S2', 'artist': 'A'}]
    provider._catalog.update(remote_catalog(tracks))
    client = _client(store, lambda: {account: provider})

    response = client.post('/home/generate', data={
        'name': 'New mix', 'tracks': json.dumps(tracks), 'mix_card': '1',
        'launch_id': 'not-indexed-yet',
    }, headers={'HX-Request': 'true'})

    saved, = store.playlists.get_playlists()
    assert response.status_code == 200
    assert [entry['videoId'] for entry in response.json()['entries']] == ['v1', 'v2']
    _mirror_on_worker(client, store, saved.id, {account: provider})
    saved = store.playlists.get_playlist(saved.id)
    assert len(provider.created) == 1
    assert saved.provider_playlist_id == provider.created[0][0]
    assert provider.added == [(saved.provider_playlist_id, ['v1', 'v2'])]


def test_mix_receipt_is_independent_of_delayed_native_indexing(store):

    class DelayedIndex(FakeClient):
        readable = False

        def get_playlist(self, playlistId, limit=100):
            if self.created and not self.readable:
                error = OSError('new playlist is not indexed yet')
                error.response = SimpleNamespace(status_code=404)
                raise error
            return super().get_playlist(playlistId, limit)

    account = store.accounts.upsert_account('main', None, True)
    provider = DelayedIndex()
    tracks = [{'video_id': 'v1', 'title': 'S1', 'artist': 'A'},
              {'video_id': 'v2', 'title': 'S2', 'artist': 'A'}]
    provider._catalog.update(remote_catalog(tracks))
    client = _client(store, lambda: {account: provider})

    response = client.post('/home/generate', data={
        'name': 'Delayed index mix', 'tracks': json.dumps(tracks), 'mix_card': '1',
        'launch_id': 'delayed-index',
    }, headers={'HX-Request': 'true'})

    saved, = store.playlists.get_playlists()
    assert response.status_code == 200
    assert [entry['videoId'] for entry in response.json()['entries']] == ['v1', 'v2']
    assert client.app.state.ctx.work.start_worker(store.youtube.reconcile_mirror,
        args=(saved.id, {account: provider})).result(5) == 'pending_create'
    assert store.playlists.get_playlist(saved.id).provider_playlist_id == provider.created[0][0]
    assert provider.added == []
    pending = client.post('/home/generate/reconcile', data={'launch_id': 'delayed-index'}).json()
    assert pending == response.json() and provider.added == []

    provider.readable = True
    _mirror_on_worker(client, store, saved.id, {account: provider})
    saved = store.playlists.get_playlist(saved.id)
    assert client.post('/home/generate/reconcile', data={'launch_id': 'delayed-index'}).json() == response.json()
    assert [row['video_id'] for row in store.charts.playlist_tracks_detail(saved.id)] == ['v1', 'v2']
    assert provider.added == [(saved.provider_playlist_id, ['v1', 'v2'])]
    assert len(provider.created) == 1
    client.post('/home/generate/reconcile', data={'launch_id': 'delayed-index'})
    assert len(provider.created) == 1 and provider.added == [(saved.provider_playlist_id, ['v1', 'v2'])]


def test_mix_launch_keeps_saved_order_while_native_mirror_is_unconfirmed(store):

    class UnconfirmedReadback(FakeClient):
        visible = False

        def get_playlist(self, playlistId, limit=100):
            detail = super().get_playlist(playlistId, limit)
            return {**detail, 'tracks': [], 'trackCount': 0} if self.added and not self.visible else detail

    account = store.accounts.upsert_account('main', None, True)
    provider = UnconfirmedReadback()
    tracks = [{'video_id': 'v1', 'title': 'S1', 'artist': 'A'},
              {'video_id': 'v2', 'title': 'S2', 'artist': 'A'}]
    provider._catalog.update(remote_catalog(tracks))
    client = _client(store, lambda: {account: provider})

    response = client.post('/home/generate', data={
        'name': 'Unconfirmed mix', 'tracks': json.dumps(tracks), 'mix_card': '1',
        'launch_id': 'unconfirmed-readback',
    }, headers={'HX-Request': 'true'})

    assert response.status_code == 200
    saved, = store.playlists.get_playlists()
    assert response.headers['X-Mix-Playback'] == '1'
    assert [entry['videoId'] for entry in response.json()['entries']] == ['v1', 'v2']
    assert client.app.state.ctx.work.start_worker(store.youtube.reconcile_mirror,
        args=(saved.id, {account: provider})).result(5) == 'pending_update'
    saved = store.playlists.get_playlist(saved.id)
    assert provider.added == [(saved.provider_playlist_id, ['v1', 'v2'])]
    assert [row['video_id'] for row in store.charts.playlist_tracks_detail(saved.id)] == ['v1', 'v2']
    receipt = client.post('/home/generate/reconcile', data={'launch_id': 'unconfirmed-readback'}).json()
    assert receipt == response.json()
    provider.visible = True
    _mirror_on_worker(client, store, saved.id, {account: provider})
    assert client.post('/home/generate/reconcile', data={'launch_id': 'unconfirmed-readback'}).json() == response.json()
    assert provider.added == [(saved.provider_playlist_id, ['v1', 'v2'])]


def test_generate_result_play_and_redirect(store):
    """Save & play opens the normal playlist without an intermediate success screen."""
    iid = store.accounts.upsert_account("main", None, True)
    fc = FakeClient()
    c = _client(store, lambda: {iid: fc})
    tracks = json.dumps([{"video_id": "v1", "title": "S1", "artist": "A", "album": "", "thumbnail": ""}])
    fc._catalog.update(remote_catalog(json.loads(tracks)))

    r = c.post("/home/generate", data={"name": "Mix - June 21 2026", "tracks": tracks,
                                       "launch_id": "mix-window"})

    assert r.status_code == 200
    assert 'data-generated-playlist=' in r.text
    assert 'gen-done' not in r.text and 'status-label--success' not in r.text
    assert 'Generated</strong> group' not in r.text
    assert 'window.location.assign("/playlist/' in r.text      # this tab goes to the playlist page
    assert 'genComplete("mix-window", false)' in r.text
    assert r.text.count('window.tcPlayPlaylist(') == 1       # this response owns the single launch


@pytest.mark.parametrize('response_kind', ['fragment', 'redirect', 'artist', 'mix_card'])
@pytest.mark.parametrize('account_state', ['missing', 'disconnected', 'connected'])
def test_generated_launch_has_one_owner(store, monkeypatch, response_kind, account_state):
    """Every saved mix uses the common player without server navigation."""
    iid = store.accounts.upsert_account('main', None, True) if account_state != 'missing' else None
    connected_account = account_state == 'connected'
    store.tracks.upsert_track('v1', 'Song', 'Artist', '', 180)
    provider = FakeClient(catalog=remote_catalog([
        {'video_id': 'v1', 'title': 'Song', 'artist': 'Artist'}]))
    c = _client(store, lambda: {iid: provider} if connected_account else {})
    ctx = c.app.state.ctx
    ctx.bridge._send = lambda frame: None
    commands, launches = ctx.generated_playlists(), []
    commands.navigate = lambda client, remote, intent, first_video_id=None: launches.append(
        (remote, intent, first_video_id))
    monkeypatch.setattr(ctx, 'generated_playlists', lambda: commands)
    data = {'name': 'One launch', 'tracks': json.dumps([
        {'video_id': 'v1', 'title': 'Song', 'artist': 'Artist'}])}
    if response_kind in ('artist', 'mix_card'):
        data['artist_start' if response_kind == 'artist' else 'mix_card'] = '1'
    response = c.post('/home/generate', data=data,
                      headers={'HX-Request': 'true'} if response_kind != 'fragment' else {})

    assert response.status_code == 200
    saved, = store.playlists.get_playlists()
    assert not launches
    if response_kind == 'mix_card':
        receipt = response.json()
        assert receipt['playlist_url'] == f'/playlist/{saved.id}'
        assert response.headers['X-Mix-Playback'] == '1'
        assert [entry['videoId'] for entry in receipt['entries']] == ['v1']
    else:
        assert 'HX-Redirect' not in response.headers
        launch = f'window.tcPlayPlaylist({saved.id})'
        assert response.text.count(launch) == 1
        if response_kind == 'artist':
            assert 'window.tcPlay(' not in response.text
    assert saved.account_id == iid


def test_generate_resolves_current_videos_in_selection_order(store):
    iid = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('preview', 'Song', 'Artist', 'Album', 180)
    store.tracks.upsert_track('second', 'Other song', 'Artist', 'Album', 190)
    recording, second = [store.tracks.track_detail(video)['recording_id'] for video in ('preview', 'second')]
    repository = store.tracks.repository
    with repository.catalog_transaction():
        repository.create_entry(recording, store.tracks.identity_key_for_video('preview'),
                                'replacement', None, 'Song', 'Artist')
    store.tracks.observe_track_entry('replacement', 'Song', 'Artist', duration_s=180)
    store.tracks.observe_track_entry('preview', 'Song', 'Artist', available=False)
    fc = FakeClient(catalog=remote_catalog([
        {'video_id': 'replacement', 'title': 'Song', 'artist': 'Artist'},
        {'video_id': 'second', 'title': 'Other song', 'artist': 'Artist'},
    ]))
    c = _client(store, lambda: {iid: fc})

    response = c.post('/home/generate', data={'name': 'Mix', 'tracks': json.dumps([
        {'recording_id': second, 'video_id': 'second'}, {'recording_id': recording, 'video_id': 'preview'},
    ])})

    assert response.status_code == 200
    saved, = store.playlists.get_playlists()
    assert [row['video_id'] for row in store.charts.playlist_tracks_detail(saved.id)] == ['second', 'replacement']
    _mirror_on_worker(c, store, saved.id, {iid: fc})
    saved = store.playlists.get_playlist(saved.id)
    assert fc.added == [(saved.provider_playlist_id, ['second', 'replacement'])]


@pytest.mark.parametrize("recipe", [{"model": "fresh"},
                                    {"model": "mode", "lane": "fresh", "mode_id": 1}])
def test_fresh_creation_starts_enrichment_and_page_rejoins(store, monkeypatch, recipe):
    from yt_playlist.providers import musicbrainz
    from yt_playlist.integrations.musicbrainz import MusicBrainzIAO
    from tests.conftest import only_provider

    # The stubbed response still goes through the provider's availability check.
    monkeypatch.setattr(musicbrainz, '_iao', MusicBrainzIAO())

    iid = store.accounts.upsert_account("main", None, True)
    store.genres.set_genres(["Rock"])
    only_provider(store, "musicbrainz")
    started, release = threading.Event(), threading.Event()

    def enrich(title, artist, *, recording_id=None, observations=None, credits=None):
        started.set()
        assert release.wait(timeout=10)
        return ["Rock"], "1998", None, [], []

    monkeypatch.setattr(musicbrainz, "enrich_full", enrich)
    with _client(store, lambda: {iid: FakeClient(catalog=remote_catalog([
            {'video_id': 'fresh1', 'title': 'New Song', 'artist': 'Artist'}]))}) as c:
        try:
            response = c.post("/home/generate", data={
                "name": "Fresh songs", "recipe": json.dumps(recipe),
                "tracks": json.dumps([{"video_id": "fresh1", "title": "New Song", "artist": "Artist"}])})

            assert response.status_code == 200
            assert started.wait(timeout=2)  # No visit to the playlist page or manual enrich click needed.
            playlist = store.playlists.get_playlists()[0]
            assert f'data-generated-playlist="{playlist.id}"' in response.text
            assert f'window.location.assign("/playlist/{playlist.id}")' in response.text
            job = c.app.state.ctx.jobs.find_active(playlist.id)
            assert job is not None
            page = c.get(f"/playlist/{playlist.id}").text
            assert f"enrichPanel({playlist.id}, {job.id}, 'waterfall'" in page
            assert c.post(f"/playlist/{playlist.id}/enrich").json()["job_id"] == job.id
        finally:
            release.set()

        events = c.get(f"/playlist/enrich/events/{job.id}").text
        delivered = [json.loads(line[6:]) for line in events.splitlines() if line.startswith('data: ')]
        assert any(event.get('row_html') for event in delivered)
        assert delivered[-1] == {'type': 'end', 'error': False}
        track = store.charts.playlist_tracks_detail(playlist.id)[0]
        assert track["genre"] == "Rock" and track["year"] == "1998"


@pytest.mark.parametrize('recipe', [{'model': 'fresh'},
                                  {'model': 'mode', 'lane': 'fresh', 'mode_id': 1}])
def test_fresh_acceptance_drains_enrichment_on_early_failure(store, monkeypatch, recipe):
    from yt_playlist.providers import waterfall

    entered, release, draining = threading.Event(), threading.Event(), threading.Event()
    contexts = []
    make_client, run_waterfall = _client, waterfall.run_waterfall

    def held_waterfall(*args, **kwargs):
        entered.set()
        assert release.wait(30), 'Controlled enrichment was not released'
        return run_waterfall(*args, **kwargs)

    def observed_client(*args, **kwargs):
        client = make_client(*args, **kwargs)
        ctx = client.app.state.ctx
        contexts.append(ctx)
        post, wait = client.post, ctx.work.wait

        def fail_after_generation(url, *args, **kwargs):
            response = post(url, *args, **kwargs)
            if url == '/home/generate':
                assert response.status_code == 200 and entered.wait(5)
                raise AssertionError('Controlled assertion after generation')
            return response

        def observed_wait(timeout):
            draining.set()
            return wait(timeout)

        monkeypatch.setattr(client, 'post', fail_after_generation)
        monkeypatch.setattr(ctx.work, 'wait', observed_wait)
        return client

    monkeypatch.setattr(waterfall, 'run_waterfall', held_waterfall)
    monkeypatch.setattr(f'{__name__}._client', observed_client)
    with ThreadPoolExecutor(max_workers=1) as executor:
        acceptance = executor.submit(test_fresh_creation_starts_enrichment_and_page_rejoins,
                                     store, monkeypatch, recipe)
        try:
            assert entered.wait(10)
            assert draining.wait(10), 'The original test did not enter application shutdown'
            assert not acceptance.done()
            assert 'playlist_enrichment' in contexts[0].work.active
        finally:
            release.set()
        with pytest.raises(AssertionError, match='Controlled assertion after generation'):
            acceptance.result(timeout=20)
    assert not contexts[0].work.active
    store.settings.set_setting('after generated app shutdown', 'usable')
    assert store.settings.get_setting('after generated app shutdown') == 'usable'


def test_non_fresh_creation_does_not_start_playlist_enrichment(store):
    iid = store.accounts.upsert_account("main", None, True)
    c = _client(store, lambda: {iid: FakeClient(catalog=remote_catalog([
        {'video_id': 'v1', 'title': 'Song', 'artist': 'Artist'}]))})
    response = c.post("/home/generate", data={
        "name": "Wheelhouse", "recipe": json.dumps({"model": "mode", "lane": "wheelhouse"}),
        "tracks": json.dumps([{"video_id": "v1", "title": "Song", "artist": "Artist"}])})
    assert response.status_code == 200
    playlist = store.playlists.get_playlists()[0]
    assert f'data-generated-playlist="{playlist.id}"' in response.text
    assert f'window.location.assign("/playlist/{playlist.id}")' in response.text
    assert not c.app.state.ctx.jobs.has_active()


def test_save_button_uses_the_common_player_without_a_provider_window(store):
    iid = store.accounts.upsert_account("main", None, True)
    t = store.tracks.upsert_track("v1", "Song", "Artist", "Alb", None, 1)
    pl = store.playlists.upsert_playlist(iid, "PL", "P", 1, "h", 1.0)
    store.playlists.set_playlist_tracks(pl, [t])
    store.history.record_history_plays(iid, 1.0, [identity_key("Song", "Artist")], source_timezone="UTC")
    store.settings.set_setting("last_sync_at", "1.0")        # synced -> the rec feed (generated cards) renders
    c = _client(store, lambda: {iid: FakeClient()})

    r = c.get("/")
    app_js = c.get("/static/playlist-generation.js")

    assert r.status_code == 200 and app_js.status_code == 200
    assert "function genOpenYT(" in app_js.text
    # The owner restored the animated transition window. It contains only the
    # loader; provider playback still belongs to the shared player.
    assert "window.open('', '_blank')" in app_js.text
    assert "document.getElementById('mix-launch-loader')" in app_js.text
    assert "tab.location.replace(record.popupUrl)" in app_js.text
    assert 'window.playbackController.play(entries)' in app_js.text


def test_generated_membership_is_retained_without_suppressing_candidates(store):
    iid = store.accounts.upsert_account("main", None, True)
    t = [store.tracks.upsert_track(f"v{i}", f"S{i}", "Art", None, None, 1) for i in range(2)]
    gen = store.playlists.upsert_playlist(iid, "PLG", "From your catalog - June 21 2026", 2, "h", 1.0)
    store.playlists.set_playlist_tracks(gen, t)
    store.playlists.set_playlist_group("PLG", "Generated")
    store.playlists.mark_generated_playlist('PLG')

    keys = store.rec_eligibility.generated_track_keys()
    assert keys == {identity_key("S0", "Art"), identity_key("S1", "Art")}
    assert not store.rec_eligibility.suppressed_candidate_keys(keys, 1)
    assert not any(keys & set(basket) for basket in store.rec_evidence.rec_baskets())


def test_generate_endpoint_rejects_empty(store):
    iid = store.accounts.upsert_account("main", None, True)
    c = _client(store, lambda: {iid: FakeClient()})
    r = c.post("/home/generate", data={"name": "x", "tracks": "[]"})
    assert r.status_code == 200 and "Couldn't save" in r.text


@pytest.fixture
def generated_card_store(tmp_path, monkeypatch, native_sql_calls):
    # Rendering consumes completed candidates, independently of genre import
    # and snapshot coordination. Keep the actual card, mode and evidence files.
    with bounded_consumer_schema((('house', 'House'),), snapshot_guards=False) as schema:
        with _file_consumer_store(tmp_path, schema, snapshot_guards=False) as database:
            with mock_snapshot_coordinator(database, monkeypatch):
                yield database


def test_home_renders_generated_cards(
        generated_card_store, unlocked_home_controls, home_routes_only, without_metadata_providers):
    store = generated_card_store
    iid = store.accounts.upsert_account("main", None, True)
    returning_listener(store, 'mixes', now=1)
    store.settings.set_setting("last_sync_at", "1.0")
    publish_live_mix_inputs(store, now=1, count=2)
    with _client(store, lambda: {iid: FakeClient()}) as c:
        r = c.get("/home/cards")
        assert r.status_code == 200
        assert "Comfort listening" in r.text and "More in your wheelhouse" in r.text
        for lane in ('comfort', 'wheelhouse'):
            assert f'hx-post="/home/generate" hx-target="#gen-{lane}"' in r.text
        assert r.text.count('title="Play this mix"') == 2


def test_comfort_proto_card_dj_ordered_with_genre(store, monkeypatch):
    """A proto-card must be ordered BEFORE it's shown: no back-to-back same artist, and genres
    attached so a genre journey is possible. Reproduces the 'comfort playlist clustered by artist,
    no genre journey' bug. The DJ used to run only at save, on data that had already dropped genre.
    Uses shuffle journey so the within-band artist-spacing guarantee applies to all items together."""
    from yt_playlist.rec import home_cards as home
    from yt_playlist.rec import recipes
    from yt_playlist.rec.surfaces import ForYouItem
    store.accounts.upsert_account("main", None, True)
    spec = ([("Hermanos", "Latin")] * 4 + [("Younger", "Electronica")] * 3
            + [("Ritmo", "Electronica")] * 2 + [("Supertramp", "Rock")])   # arrives artist-clustered
    items = []
    for i, (art, genre) in enumerate(spec):
        tid = store.tracks.upsert_track(f"v{i}", f"S{i}", art, "", None, 1)
        store.tracks.set_track_genre(tid, genre)
        items.append(ForYouItem(f"S{i}", art, "", f"v{i}", None, 5, "most-played",
                                identity_key(f"S{i}", art), "comfort"))
    monkeypatch.setattr(recipes, "roll_recipe",
                        lambda *a, **k: {"facets": {}, "journey": "shuffle", "dj": {"seed": 1}})

    card = home._carded(store, "comfort", "Comfort listening", items, now=1.0)

    out = card["tracks"]
    assert len(out) == len(items)                                   # all rows survive the ordering
    adj_same = sum(1 for a, b in zip(out, out[1:]) if a.artist == b.artist)
    assert adj_same == 0                                            # artists spaced in the PREVIEW
    assert all(getattr(t, "genre", "") for t in out)               # genres attached -> journey possible


def test_create_generated_playlist_stores_recipe_and_versions(store):
    from yt_playlist.library import executor, playlist_undo
    iid = store.accounts.upsert_account("main", None, True)
    fc = FakeClient()
    tracks = [{"video_id": f"v{i}", "title": f"S{i}", "artist": "A" if i % 2 else "B"} for i in range(4)]
    fc._catalog.update(remote_catalog(tracks))
    recipe = {"model": "fresh", "facets": {"genres": ["house"], "eras": ["2010"]},
              "dj": {"stickiness": 0.0, "seed": 5}}
    r1 = playlist_generated.create_generated_playlist(store, "Fresh songs - June 21 2026", list(tracks),
                                            fc, now=1.0, account_id=iid, recipe=recipe)
    assert r1["title"] == "Fresh songs - June 21 2026 #1"          # versioned at save
    assert r1['new_ytm'] is not None
    scope = store.playlists.get_playlist(r1['pid']).playlist_scope_id
    assert store.playlist_recipes.get_recipe(scope)["facets"]["genres"] == ["house"]
    r2 = playlist_generated.create_generated_playlist(store, "Fresh songs - June 21 2026", list(tracks),
                                            fc, now=2.0, account_id=iid, recipe=recipe)
    assert r2["title"] == "Fresh songs - June 21 2026 #2"          # next version that day


def test_generated_selection_without_account_remains_complete_and_mirrors_on_return(store):
    from yt_playlist.composition.generated_composition import generated_playlists
    from tests.conftest import _track

    selected = [{'video_id': 'offline', 'title': 'Offline', 'artist': 'Artist', 'duration': 200}]
    result = generated_playlists(store, lambda: 1).create('Saved offline', selected)
    playlist = result['pid']
    assert result['new_ytm'] is None
    assert [row['video_id'] for row in store.youtube.mirror_state(playlist)['entries']] == ['offline']

    account = store.accounts.upsert_account('main', None, True)
    client = FakeClient(catalog={'offline': _track('offline', 'Offline', 'Artist', set_video_id='owned-offline')})
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    assert [row['videoId'] for row in client._tracks['PL_NEW_0']] == ['offline']


def test_create_and_record_logs_the_save_action_only_when_something_was_added(store, monkeypatch):
    from yt_playlist.composition import generated_composition
    from yt_playlist.rec import measurement

    iid = store.accounts.upsert_account("main", None, True)
    fc = FakeClient()
    tracks = [{"video_id": "v0", "title": "S0", "artist": "A"}]
    fc._catalog.update(remote_catalog(tracks))
    calls = []
    monkeypatch.setattr(measurement, "record_action", lambda *a, **k: calls.append((a, k)))
    result = generated_composition.generated_playlists(store, lambda: 1.0).create("Shared command", tracks, client=fc,
        account_id=iid, recipe={"model": "road_trip"})
    assert result["added"] == 1
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[:3] == (store, "save", 1.0)
    assert kwargs == {"playlist_id": result["pid"], "event_id": f"generate:{result['new_ytm']}", "generated": True}


# --- garbage collection of unplayed generated playlists (daily worker) -------------------------

def _seed_generated_at(store, iid, created, n=3, ytm="PLG"):
    """A Generated-group playlist of n unplayed tracks whose first_seen (creation) is `created`."""
    pid = store.playlists.upsert_playlist(iid, ytm, "Gen mix", n, "h", created, created_at=created)
    tids = [store.tracks.upsert_track(f"{ytm}{i}", f"{ytm}T{i}", "GenArt", None, None, 1) for i in range(n)]
    store.playlists.set_playlist_tracks(pid, tids)
    store.playlists.set_playlist_group(ytm, "Generated")
    store.playlists.mark_generated_playlist(ytm)
    return pid, ytm, {identity_key(f"{ytm}T{i}", "GenArt") for i in range(n)}


def test_gc_deletes_stale_unplayed_generated(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    from yt_playlist.library import executor, playlist_undo
    from yt_playlist.util.action_kinds import is_undoable
    iid = store.accounts.upsert_account("main", None, True)
    day = 86400.0; now = 100 * day
    pid, ytm, _ = _seed_generated_at(store, iid, created=now - 10 * day)   # 10d old, never played
    fc = FakeClient()

    collected = playlist_generated.gc_generated_playlists(store, {iid: fc}, now)     # 7-day grace by default

    assert [c["ytm"] for c in collected] == [ytm]
    assert store.playlists.get_playlist(pid) is None         # pruned locally
    assert fc.deleted == [ytm]                      # deleted on YouTube
    act = store.actions.get_actions()[0]
    assert act.kind == "gc_generated" and is_undoable(act.kind)


@pytest.mark.parametrize('age', [35, 2 * 86400, 7 * 86400 - 1])
@pytest.mark.parametrize('known_creation', [False, True])
def test_gc_keeps_new_unplayed_generated(store, monkeypatch, tmp_path, age, known_creation):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid = store.accounts.upsert_account("main", None, True)
    now = 100 * 86400.0
    pid, ytm, _ = _seed_generated_at(store, iid, created=now - age)
    if not known_creation:
        with store.conn:
            store.conn.execute('UPDATE playlists SET created_at=NULL WHERE id=?', (pid,))
    fc = FakeClient()

    assert playlist_generated.gc_generated_playlists(store, {iid: fc}, now) == []
    assert store.playlists.get_playlist(pid) is not None and fc.deleted == []
    assert store.actions.get_actions() == []


@pytest.mark.parametrize('grace_days', [3, 7])
@pytest.mark.parametrize('offset', [-1, 0, 1])
def test_gc_waits_for_configured_creation_grace(store, grace_days, offset):
    iid = store.accounts.upsert_account('main', None, True)
    now = 100 * 86400.0
    rec_params.set_param(store, 'generated_gc_days', grace_days)
    pid, ytm, _ = _seed_generated_at(store, iid, created=now - grace_days * 86400 - offset)
    client = FakeClient()

    collected = playlist_generated.gc_generated_playlists(store, {iid: client}, now)

    assert [row['ytm'] for row in collected] == ([ytm] if offset >= 0 else [])
    assert client.deleted == ([ytm] if offset >= 0 else [])
    assert (store.playlists.get_playlist(pid) is None) == (offset >= 0)


@pytest.mark.parametrize('past_boundary', [0, 1])
def test_gc_uses_configured_window_for_own_playlist_playback(store, monkeypatch, tmp_path, past_boundary):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid = store.accounts.upsert_account('main', None, True)
    day, now = 86400.0, 100 * 86400.0
    rec_params.set_param(store, 'generated_gc_days', 3)
    pid, ytm, _ = _seed_generated_at(store, iid, created=now - 10 * day, n=4)
    played_at = now - 3 * day - past_boundary
    assert store.history.record_play_event(iid, identity_key('PLGT0', 'GenArt'), 'PLG0',
                                           played_at, playlist_ytm_id=ytm)
    assert store.charts.get_playlist_playback_stats()[pid] == (played_at, 1)
    client = FakeClient()
    collected = playlist_generated.gc_generated_playlists(store, {iid: client}, now)
    assert [row['ytm'] for row in collected] == ([ytm] if past_boundary else [])
    assert client.deleted == ([ytm] if past_boundary else [])


def test_gc_counts_live_generated_playback_without_feeding_organic_history(store):
    iid = store.accounts.upsert_account('main', None, True)
    day, now = 86400.0, 100 * 86400.0
    pid, ytm, _ = _seed_generated_at(store, iid, created=now - 10 * day, n=4)
    store.history.record_play_event(iid, identity_key('PLGT0', 'GenArt'), 'PLG0',
                                    now - day, playlist_ytm_id=ytm)
    assert all(at is None for at in store.charts.get_playlist_track_recency()[pid])
    assert playlist_generated.gc_generated_playlists(store, {iid: FakeClient()}, now) == []
    assert store.playlists.get_playlist(pid) is not None


@pytest.mark.parametrize('context', ['OTHER_PLAYLIST', 'OTHER_RADIO', None])
def test_gc_deletes_generated_played_only_elsewhere(store, monkeypatch, tmp_path, context):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid = store.accounts.upsert_account("main", None, True)
    day = 86400.0; now = 100 * day
    pid, ytm, keys = _seed_generated_at(store, iid, created=now - 10 * day, n=4)
    store.history.record_history_plays(iid, now - day, list(keys), source_timezone='UTC')
    if context:
        elsewhere = store.playlists.upsert_playlist(iid, context, context, 4, 'other', now - day)
        store.playlists.set_playlist_tracks(elsewhere, store.playlists.get_playlist_track_ids(pid))
        if context == 'OTHER_RADIO':
            store.playlists.mark_generated_playlist(context)
    for i in range(4):
        assert store.history.record_play_event(iid, identity_key(f'PLGT{i}', 'GenArt'), f'PLG{i}',
                                               now - 10 + i, playlist_ytm_id=context)
    fc = FakeClient()

    collected = playlist_generated.gc_generated_playlists(store, {iid: fc}, now)
    assert [c['ytm'] for c in collected] == [ytm]
    assert fc.deleted == [ytm]


def test_gc_keeps_new_generated_with_only_precreation_plays(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid = store.accounts.upsert_account("main", None, True)
    day = 86400.0; now = 100 * day
    pid, ytm, _keys = _seed_generated_at(store, iid, created=now - 2 * day)
    store.history.record_play_event(iid, identity_key('PLGT0', 'GenArt'), 'PLG0',
                                    now - 3 * day, playlist_ytm_id=ytm)
    fc = FakeClient()

    collected = playlist_generated.gc_generated_playlists(store, {iid: fc}, now)
    assert collected == []
    assert store.playlists.get_playlist(pid) is not None and fc.deleted == []


def test_gc_keeps_shared_generated_playlist_played_by_its_other_account(store):
    owner = store.accounts.upsert_account('Owner', None, True)
    other = store.accounts.upsert_account('Other', 'other', False)
    now = 100 * 86400
    pid, ytm, _ = _seed_generated_at(store, owner, created=now - 10 * 86400)
    other_pid = store.playlists.upsert_playlist(other, ytm, 'Same playlist', 3, 'h', now - 10 * 86400)
    store.history.record_play_event(other, identity_key('PLGT0', 'GenArt'), 'PLG0', now, playlist_ytm_id=ytm)
    assert store.charts.get_playlist_playback_stats() == {other_pid: (now, 1)}

    client = FakeClient()
    assert playlist_generated.gc_generated_playlists(store, {owner: client, other: client}, now) == []
    assert store.playlists.get_playlist(pid) is not None and client.deleted == []


def test_gc_ignores_non_generated_playlists(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    from yt_playlist.library import executor, playlist_undo
    iid = store.accounts.upsert_account("main", None, True)
    day = 86400.0; now = 100 * day
    t = store.tracks.upsert_track("v1", "S", "A", None, None, 1)
    pl = store.playlists.upsert_playlist(iid, "PLN", "Normal", 1, "h", now - 30 * day)   # old + unplayed, but real
    store.playlists.set_playlist_tracks(pl, [t])
    fc = FakeClient()

    assert playlist_generated.gc_generated_playlists(store, {iid: fc}, now) == []
    assert store.playlists.get_playlist(pl) is not None and fc.deleted == []


def test_gc_deletion_is_undoable(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    from yt_playlist.library import executor, playlist_undo
    iid = store.accounts.upsert_account("main", None, True)
    day = 86400.0; now = 100 * day
    _pid, ytm, _ = _seed_generated_at(store, iid, created=now - 10 * day)
    fc = FakeClient()
    playlist_generated.gc_generated_playlists(store, {iid: fc}, now)
    aid = store.actions.get_actions()[0].id

    playlist_undo.undo_action(store, aid, {iid: fc}, now + day)
    assert fc.created and fc.created[0][1] == "Gen mix"     # recreated from backup
    assert store.actions.get_action(aid).status == "undone"


def test_carded_orders_by_recipe_journey(store, monkeypatch):
    """_carded must order the proto by the recipe's journey. Force 'warm_up' and assert the preview
    rises in energy thirds (and still spaces artists / carries genre)."""
    from yt_playlist.rec import home_cards as home
    from tests.musical_support import publish_intensities
    from yt_playlist.rec import musical_character, recipes
    from yt_playlist.rec.surfaces import ForYouItem
    store.accounts.upsert_account("main", None, True)
    # mellow vs intense families, interleaved so source order is NOT already sorted.
    spec = [("ambient", "Calm"), ("metal", "Loud"), ("classical", "Calm"), ("punk", "Loud"),
            ("folk", "Calm"), ("dnb", "Loud"), ("jazz", "Calm"), ("trance", "Loud"),
            ("blues", "Calm"), ("techno", "Loud"), ("ambient", "Calm"), ("metal", "Loud")]
    items = []
    for i, (genre, artist) in enumerate(spec):
        tid = store.tracks.upsert_track(f"v{i}", f"S{i}", artist, "", None, 1)
        store.tracks.set_track_genre(tid, genre)
        items.append(ForYouItem(f"S{i}", artist, "", f"v{i}", None, 1, "r",
                                identity_key(f"S{i}", artist), "comfort"))
    publish_intensities(store, {track.key: 0 if track.artist == 'Calm' else 1 for track in items})
    monkeypatch.setattr(recipes, "roll_recipe",
                        lambda *a, **k: {"facets": {}, "journey": "warm_up", "dj": {"seed": 1}})

    card = home._carded(store, "comfort", "Comfort listening", list(items), now=1.0)

    out = card["tracks"]
    assert card["recipe"]["journey"] == "warm_up"
    profiles = musical_character.load(store, [t.key for t in out])
    e = [musical_character.intensity({'musical': profiles[t.key]}) for t in out]
    thirds = [sum(e[:4]) / 4, sum(e[4:8]) / 4, sum(e[8:]) / 4]
    assert thirds[0] < thirds[1] < thirds[2]               # warm_up rises across ALL thirds (shuffle ~17%)
    assert all(getattr(t, "genre", "") for t in out)        # genres still attached


def test_generated_mix_saves_complete_genre_and_era_title_everywhere(store):
    from datetime import datetime
    from html import unescape
    import re
    from yt_playlist.rec import home_cards
    from tests.test_playlists_web import playlist_rows

    iid = store.accounts.upsert_account("main", None, True)
    tracks = []
    for i in range(4):
        tid = store.tracks.upsert_track(f"m{i}", f"Track {i}", f"Artist {i}", "", 180, 1)
        store.tracks.set_track_genre(tid, "Space Rock")
        store.tracks.set_track_year(tid, "1994")
        tracks.append({"video_id": f"m{i}", "title": f"Track {i}", "artist": f"Artist {i}",
                       "album": "", "thumbnail": "", "genre": "Space Rock", "year": 1994})
    when = datetime(2026, 12, 4, 12, 0).timestamp()
    proto = home_cards._proto(store, "comfort", "Comfort listening", tracks, now=when, vibe="relax")
    assert proto["name"] == "Comfort listening with mostly space rock from the 1990s - Relax - December 4 2026"

    fc = FakeClient()
    fc._catalog.update(remote_catalog(tracks))
    c = _client(store, lambda: {iid: fc})
    payload = [{"video_id": t["video_id"], "title": t["title"], "artist": t["artist"],
                "album": "", "thumbnail": ""} for t in tracks]
    r = c.post("/home/generate", data={"name": proto["name"], "tracks": json.dumps(payload),
                                       "recipe": json.dumps({"model": "mode", "lane": "comfort", "vibe": "relax"})})
    assert r.status_code == 200
    expected_title = proto["name"] + " #1"
    saved, = store.playlists.get_playlists()
    assert saved.title == expected_title
    _mirror_on_worker(c, store, saved.id, {iid: fc})
    assert fc.created[0][1] == expected_title

    rows = playlist_rows(c.get("/playlists").text)
    assert any(row["id"] == saved.id and row["title"] == expected_title for row in rows)

    detail = c.get(f"/playlist/{saved.id}").text
    heading = re.search(r'<h1\b[^>]*>(.*?)</h1>', detail, re.S)
    assert heading is not None
    assert unescape(heading[1].strip()) == "Mostly space rock from the 1990s"
    assert "pl-type-badge" in detail and "Comfort listening" in detail
    assert "pl-vibe-badge" in detail and "Relax" in detail
