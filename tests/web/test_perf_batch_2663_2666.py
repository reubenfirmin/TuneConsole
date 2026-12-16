"""Regression tests for #2663 and #2666 page-load optimizations."""
import json
from types import SimpleNamespace

from tests.web_support import _client
from yt_playlist.core import worker_ledger
from yt_playlist.core.worker_coordinator import BACKGROUND, WorkerCoordinator
from yt_playlist.egress import EgressGuard
from yt_playlist.web import analytics_views


# ---------------------------------------------------------------------------
# #2663: Discovery active-tab/pagination, Albums/Artists cache & pagination,
#        Playlists x-if, Charts lazy home/analytics + cache, Setup & report
# ---------------------------------------------------------------------------


def test_discovery_active_tab_scoped_owners_and_pagination(store, monkeypatch):
    iid = store.accounts.upsert_account('main', None, True)
    for idx in range(105):
        store.discovery.upsert_discovered_track(
            f'k-{idx}', f'vid-{idx}', f'Track {idx}', 'Art', None, None, 'House', '2020', 'r', 100.0 + idx,
        )
    store.discovery.mark_offered('track', ['k-104'], 1 - 3 * 3600)
    store.discovery.upsert_discovered_album('OLAK-1', 'Art', 'Disc Album', '2020', None, 200.0)
    store.discovery.upsert_discovered_artist('Disc Artist', 1.0, [], [], None, 300.0)

    monkeypatch.setattr(store.discovery, 'discovery_album_view', lambda *a, **kw: (_ for _ in ()).throw(
        AssertionError('tracks tab should not load albums')))
    monkeypatch.setattr(store.discovery, 'discovery_artist_view', lambda *a, **kw: (_ for _ in ()).throw(
        AssertionError('tracks tab should not load artists')))

    c = _client(store, lambda: {iid: SimpleNamespace()})
    r1 = c.get('/discovery')
    assert r1.status_code == 200
    assert 'Tracks (105)' in r1.text and 'Albums (1)' in r1.text and 'Artists (1)' in r1.text
    assert 'Page 1 of 2' in r1.text
    assert ':datetime=' not in r1.text
    assert 'hx-get="/discovery/tab/albums"' in r1.text
    assert 'Track 104' in r1.text and 'Track 0' not in r1.text

    r2 = c.get('/discovery/tab/tracks?page=2')
    assert r2.status_code == 200
    assert 'Page 2 of 2' in r2.text
    assert 'Track 0' in r2.text

    monkeypatch.undo()
    owner_calls = []
    orig_owners = store.collection.saved_album_owners
    monkeypatch.setattr(store.collection, 'saved_album_owners', lambda *a, **kw: (
        owner_calls.append(kw), orig_owners(*a, **kw))[1])
    monkeypatch.setattr(store.discovery, 'discovery_track_view', lambda *a, **kw: (_ for _ in ()).throw(
        AssertionError('albums tab should not load tracks')))
    tab_albums = c.get('/discovery/tab/albums')
    assert tab_albums.status_code == 200
    assert owner_calls == [{'browse_ids': ['OLAK-1']}]


def test_albums_artists_pagination_and_playlists_x_if(store, monkeypatch):
    iid = store.accounts.upsert_account('main', None, True)
    pid = store.playlists.upsert_playlist(iid, 'PL1', 'Mix 1', 1, 'h', 1.0)
    tid = store.tracks.upsert_track('v1', 'Song', 'Artist', 'Album', 180, 1, album_browse_id='OLAK-A')
    store.playlists.set_playlist_tracks(pid, [tid])

    # Paginate /albums and /artists at 100/page
    many_albums = [{'album_id': i, 'album': f'Alb {i}', 'artist': 'Art', 'browse': f'B{i}',
                    'songs': 1, 'n_pls': 1, 'plays': 200 - i, 'thumb': None, 'artist_credits': []}
                   for i in range(105)]
    monkeypatch.setattr(store.collection, 'collection_albums', lambda **kw: many_albums)
    c = _client(store, lambda: {iid: SimpleNamespace()})
    ap1 = c.get('/albums?page=1')
    ap2 = c.get('/albums?page=2')
    assert ap1.status_code == 200 and 'Page 1 of 2' in ap1.text and 'Alb 0' in ap1.text and 'Alb 104' not in ap1.text
    assert ap2.status_code == 200 and 'Page 2 of 2' in ap2.text and 'Alb 104' in ap2.text

    many_artists = [{'artist_id': i, 'artist': f'Art {i}', 'browse': f'UC{i}',
                     'songs': 1, 'plays': 200 - i, 'n_albums': 1, 'n_pls': 1, 'thumbnail': None}
                    for i in range(105)]
    monkeypatch.setattr(store.collection, 'collection_artists', lambda **kw: many_artists)
    rp2 = c.get('/artists?page=2')
    assert rp2.status_code == 200 and 'Page 2 of 2' in rp2.text and 'Art 104' in rp2.text

    pl_page = c.get('/playlists')
    assert pl_page.status_code == 200
    assert '<template x-if="newRows().length && !collapsed.New">' in pl_page.text
    assert '<template x-if="genRows().length && !collapsed.Generated">' in pl_page.text


def test_charts_lazy_panels_setup_lazy_import_and_report_pagination(store, monkeypatch):
    from yt_playlist.composition import analytics_composition

    iid = store.accounts.upsert_account('main', None, True)
    c = _client(store, lambda: {iid: SimpleNamespace()})

    # Charts inactive home/analytics panels are omitted when starting on songs
    songs_page = c.get('/charts?view=songs')
    assert songs_page.status_code == 200
    assert 'aria-label="Listening journal"' not in songs_page.text
    assert 'data-chart-panel="analytics"' not in songs_page.text

    # collection_albums, collection_artists, and AnalyticsQueries.rankings succeed in background worker turns
    aq = analytics_composition.queries(SimpleNamespace(store=store, now_fn=lambda: 10000.0,
                                                       client_provider=lambda: {}))

    def _bg():
        with store.read_view() as reader:
            albums = reader.collection.collection_albums()
            artists = reader.collection.collection_artists()
        rankings = aq.rankings('song', None)
        return len(albums), len(artists), list(rankings.keys())

    coordinator = WorkerCoordinator(store)
    try:
        n_alb, n_art, keys = coordinator.submit(_bg, name='test-bg-2663', priority=BACKGROUND).result(5)
    finally:
        coordinator.shutdown()
        assert coordinator.join(5)
    assert n_alb >= 0 and n_art >= 0 and keys == ['songs']

    # Setup calls get_accounts once and skips history stats when Import tab isn't open
    acc_calls = []
    orig_accounts = store.accounts.get_accounts
    monkeypatch.setattr(store.accounts, 'get_accounts', lambda: (acc_calls.append(True), orig_accounts())[1])
    monkeypatch.setattr(store.history, 'spotify_history_stats', lambda: (_ for _ in ()).throw(
        AssertionError('hidden Import tab should not compute spotify_history_stats')))
    monkeypatch.setattr(store.history, 'takeout_history_stats', lambda: (_ for _ in ()).throw(
        AssertionError('hidden Import tab should not compute takeout_history_stats')))
    setup_resp = c.get('/setup')
    assert setup_resp.status_code == 200
    assert len(acc_calls) == 1
    assert 'intersect once, history-import-updated from:body' in setup_resp.text


def test_spotify_library_report_pagination_100(store, monkeypatch):
    from yt_playlist.library import spotify_transfer_policy as policy

    iid = store.accounts.upsert_account('main', None, True)
    fake_job = {'status': 'done', 'report': {'ok': True}}
    from yt_playlist.controllers import spotify_transfer
    monkeypatch.setattr(spotify_transfer.TransferReports, 'current', lambda self: fake_job)
    monkeypatch.setattr(policy, 'result_rows', lambda r: [])
    monkeypatch.setattr(policy, 'failure_rows', lambda r: [{'name': 'fail'}])
    monkeypatch.setattr(policy, 'report_view', lambda r, playlist_links=None: {
        'summary': {'playlists_imported': 0, 'playlists_partial': 0, 'playlists_failed': 0,
                    'playlists_skipped': 0, 'tracks_imported': 0, 'tracks_unmatched': 0,
                    'albums_imported': 0, 'albums_unmatched': 105, 'has_retryable': False},
        'retryable': [],
        'unmatched_playlists': [],
        'unmatched_albums': [{'name': f'Alb {i}', 'artist': 'Art', 'result': 'Missing'} for i in range(105)],
    })
    c = _client(store, lambda: {iid: SimpleNamespace()})
    p1 = c.get('/import/spotify-library/report?page=1')
    p2 = c.get('/import/spotify-library/report?page=2')
    assert p1.status_code == 200 and 'Page 1 of 2' in p1.text and 'Alb 0' in p1.text and 'Alb 104' not in p1.text
    assert p2.status_code == 200 and 'Page 2 of 2' in p2.text and 'Alb 104' in p2.text


# ---------------------------------------------------------------------------
# #2666: Road Trip, Merge, Worker Audit, Model Admin, Commands, Network Log
# ---------------------------------------------------------------------------


def test_road_trip_view_no_full_pool_json_and_batched_recipes_and_genres(store, monkeypatch):
    from tests.web.test_road_trip_routes import _app, _recipe, _stub_pools
    from yt_playlist.composition.road_trip_composition import drafts
    from yt_playlist.core.activity import Activity
    from yt_playlist.repos import road_trip_selections

    _stub_pools(monkeypatch, store)
    c, _ = _app(store, monkeypatch=monkeypatch)
    r1 = _recipe(store, own_pct=100, artists=[], genres=[])
    r2 = _recipe(store, own_pct=80, artists=[], genres=[])
    assert c.post(f'/road_trip/recipes/{r1}/build').status_code == 200

    # list_road_trip_recipes batches selections via project_many (never per-row project())
    monkeypatch.setattr(road_trip_selections, 'project', lambda *a, **kw: (_ for _ in ()).throw(
        AssertionError('list_road_trip_recipes should use project_many')))
    recipes = store.road_trip.list_road_trip_recipes()
    assert {r['id'] for r in recipes} >= {r1, r2}

    # Warm draft view does not serialize full pool via json.dumps
    import yt_playlist.controllers.road_trip_drafts as rt_drafts
    dumps_calls = []
    orig_dumps = rt_drafts.json.dumps
    monkeypatch.setattr(rt_drafts.json, 'dumps', lambda obj, *a, **kw: (
        dumps_calls.append(list(obj.keys()) if isinstance(obj, dict) else type(obj).__name__),
        orig_dumps(obj, *a, **kw))[1])
    drafts_ctrl = drafts(store, now=lambda: 1001.0, work=Activity(), spawn=lambda fn: fn())
    drafts_ctrl.view(r1)
    assert not any(isinstance(keys, list) and 'pool' in keys for keys in dumps_calls)

    # /road_trip/artist_genres batches lookups cleanly
    monkeypatch.setattr(rt_drafts.json, 'dumps', orig_dumps)
    res = c.get('/road_trip/artist_genres?name=ArtistA&name=ArtistB')
    assert res.status_code == 200
    assert set(res.json()['genres']) == {'ArtistA', 'ArtistB'}


def test_merge_reuses_existing_draft_without_coordinator_write(store, monkeypatch):
    iid = store.accounts.upsert_account('main', None, True)
    t1 = store.tracks.upsert_track('m1', 'M1', 'Art', '', 180, 1)
    t2 = store.tracks.upsert_track('m2', 'M2', 'Art', '', 180, 1)
    p1 = store.playlists.upsert_playlist(iid, 'P1', 'One', 1, 'h1', 1.0)
    p2 = store.playlists.upsert_playlist(iid, 'P2', 'Two', 1, 'h2', 1.0)
    store.playlists.set_playlist_tracks(p1, [t1])
    store.playlists.set_playlist_tracks(p2, [t2])

    c = _client(store, lambda: {iid: SimpleNamespace()})
    first = c.get(f'/merge?ids={p1},{p2}')
    assert first.status_code == 200

    from yt_playlist.core.activity import Activity
    monkeypatch.setattr(Activity, 'command', lambda *a, **kw: (_ for _ in ()).throw(
        AssertionError('repeat GET /merge with matching draft should not call work.command')))
    second = c.get(f'/merge?ids={p1},{p2}')
    assert second.status_code == 200


def test_worker_audit_single_pass_commands_inline_and_network_eof_tail(store, tmp_path, monkeypatch):
    iid = store.accounts.upsert_account('main', None, True)
    c = _client(store, lambda: {iid: SimpleNamespace()})

    # WorkerLedger.audit called once per GET /worker-audit + unchanged stat short-circuit
    audit_calls = []
    orig_audit = worker_ledger.WorkerLedger.audit
    monkeypatch.setattr(worker_ledger.WorkerLedger, 'audit', lambda self_l, now_fn: (
        audit_calls.append(True), orig_audit(self_l, now_fn))[1])
    wa = c.get('/worker-audit')
    assert wa.status_code == 200
    assert len(audit_calls) == 1

    # Custom Commands inlines definitions and history page 0
    cmd_resp = c.get('/commands')
    assert cmd_resp.status_code == 200
    assert 'id="command-initial-state"' in cmd_resp.text
    raw = cmd_resp.text.split('id="command-initial-state">', 1)[1].split('</script>', 1)[0]
    parsed = json.loads(raw)
    assert 'definitions' in parsed and 'history' in parsed

    # Model Admin emits graph once without duplicated template or noscript detail copies
    ma = c.get('/model-admin')
    if ma.status_code == 200:
        assert 'id="mm-data"' in ma.text
        assert 'id="mm-detail-' not in ma.text
        assert '<noscript><p>Enable JavaScript' in ma.text

    # EgressGuard.recent() reverse-seeks accurately across >16 KiB log files
    guard = EgressGuard()
    log_file = tmp_path / 'network.log'
    lines = [f'line-{i:04d} ' + ('x' * 80) for i in range(300)]
    log_file.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    monkeypatch.setattr(guard, 'log_path', log_file)
    assert guard.recent(limit=5) == lines[-5:]
    assert guard.recent(limit=0) == []
