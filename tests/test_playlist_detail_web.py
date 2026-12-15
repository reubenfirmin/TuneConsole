"""Contract tests for the htmx playlist-detail routes (rename / track-year / track-genre /
remove-track / reorder / alternates / add-tracks / lastfm-key).

These routes now consume form data and return _partials fragments (or HX-Refresh), instead of
the old JSON payloads. Coverage moved here from the JSON-based tests in test_web.py as each
route is converted.
"""
import json
import re
from contextlib import ExitStack
from html import unescape

import pytest

from tests.conftest import FakeClient, _track
from tests.store_fixture_support import bounded_consumer_schema, native_sql_calls, without_query_timing
from tests.recommendation_support import seed_publication_subjects
from tests.web_support import _client


@pytest.fixture(scope='session')
def _pristine_current_schema():
    with bounded_consumer_schema((('jazz', 'Jazz'), ('rock', 'Rock'),
                                  ('techno', 'Techno'), ('house', 'House'))) as schema:
        yield schema


@pytest.fixture(autouse=True)
def playlist_routes(monkeypatch, store):
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import actions, app_update, audio_vibes, playlists, setup

    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [
        module.build(ctx) for module in (actions, app_update, audio_vibes, playlists, setup)])
    make_client = _client
    with ExitStack() as clients:
        def client(store, provider):
            return clients.enter_context(make_client(store, provider))

        monkeypatch.setattr(f'{__name__}._client', client)
        yield




def _refreshes(r):
    return r.status_code == 200 and r.headers.get("hx-refresh") == "true"


# --- rename ---

def test_rename_returns_head_fragment(store):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PL1", "Old Name", 1, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [store.tracks.upsert_track("v0", "S", "X", "Al", 200, 1)])
    fc = FakeClient()
    c = _client(store, lambda: {iid: fc})

    r = c.post(f"/playlist/{a}/rename", data={"title": "  New Name  "})
    assert r.status_code == 200
    assert "<!doctype html>" not in r.text.lower()        # a fragment, not the whole page
    assert "New Name" in r.text and 'id="pl-title"' in r.text
    assert store.playlists.get_playlist(a).title == "New Name"       # trimmed + persisted
    assert fc.edited == []  # the local edit is reconciled with YouTube separately


def test_playlist_page_uses_current_local_edit_revision_after_two_changes(store):
    iid, pid = _seed_one_track(store)
    client = _client(store, lambda: {iid: FakeClient()})
    for title in ('First', 'Second'):
        saved = store.playlists.device_playlist(pid)
        assert store.playlists.edit_device_playlist(pid, saved['content_hash'], 'settings', title=title)
        saved = store.playlists.device_playlist(pid)
        page = client.get(f'/playlist/{pid}')
        assert f'name="revision" value="{saved["content_hash"]}"' in page.text
    assert store.playlists.get_playlist(pid).title == 'Second'
    response = client.post(f'/playlist/{pid}/edit', data={
        'revision': saved['content_hash'], 'action': 'undo'}, follow_redirects=False)
    assert response.status_code == 303
    assert store.playlists.get_playlist(pid).title == 'First'


def test_playlist_page_keeps_conflicts_out_of_listener_controls(store):
    from tests.test_playlist_mirroring import MirrorClient, _playlist

    account = store.accounts.upsert_account('main', None, True)
    pid = _playlist(store, account, 'one', 'two')
    provider = MirrorClient()
    assert store.youtube.reconcile_mirror(pid, {account: provider}) == 'pending_update'
    assert store.youtube.reconcile_mirror(pid, {account: provider}) == 'confirmed'
    remote = store.playlists.get_playlist(pid).provider_playlist_id
    saved = store.playlists.device_playlist(pid)
    store.playlists.edit_device_playlist(pid, saved['content_hash'], 'remove',
                                         occurrence=saved['entries'][1]['id'])
    provider.playlists[remote]['tracks'].append(provider._track('three'))
    assert store.youtube.reconcile_mirror(pid, {account: provider}) == 'conflict'

    client = _client(store, lambda: {account: provider})
    page = client.get(f'/playlist/{pid}')
    assert page.status_code == 200
    assert 'Changes to this playlist also happened' not in page.text
    assert 'Keep this order' not in page.text and 'Use YouTube changes' not in page.text
    assert 'Choose playlist changes' not in page.text
    assert client.post(f'/playlist/{pid}/resolve-order', data={'choice': 'youtube'}).status_code == 404
    assert [entry['video_id'] for entry in store.youtube.mirror_state(pid)['entries']] == [
        'one']


def test_rename_empty_rejects_without_global_toast(store):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PL1", "Keep", 1, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [store.tracks.upsert_track("v0", "S", "X", "Al", 200, 1)])
    c = _client(store, lambda: {iid: FakeClient()})

    r = c.post(f"/playlist/{a}/rename", data={"title": "   "})
    assert r.status_code == 422
    assert r.headers.get("hx-reswap") == "none"
    assert r.json() == {"validation": "playlist_name_required"}
    assert '#toasts' not in r.text and 'toast-err' not in r.text
    assert store.playlists.get_playlist(a).title == "Keep"           # unchanged


# --- track genre / year (shared track_row fragment) ---

def _seed_one_track(store):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PL1", "Mix", 1, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [store.tracks.upsert_track("v0", "S0", "X", "Al", 200, 1)])
    return iid, a


def test_track_genre_returns_row_fragment(store):
    iid, a = _seed_one_track(store)
    c = _client(store, lambda: {iid: FakeClient()})
    r = c.post(f"/playlist/{a}/track-genre", data={"video_id": "v0", "genre": "Jazz"})
    assert r.status_code == 200
    assert "<!doctype html>" not in r.text.lower()
    assert 'class="srow"' in r.text and 'data-vid="v0"' in r.text   # the <tr> swap unit
    assert "Jazz" in r.text                                          # rendered into the genre cell
    assert f'data-play-playlist="{a}"' in r.text and 'data-play-index="0"' in r.text
    assert {t["video_id"]: t["genre"] for t in store.charts.playlist_tracks_detail(a)} == {"v0": "Jazz"}
    assert r.headers['hx-trigger'] == 'playlist-metadata-changed'


def test_track_genre_no_vid_rejects_without_toast(store):
    iid, a = _seed_one_track(store)
    c = _client(store, lambda: {iid: FakeClient()})
    r = c.post(f"/playlist/{a}/track-genre", data={"genre": "Jazz"})
    assert r.status_code == 422 and r.headers.get("hx-reswap") == "none"
    assert r.json() == {"validation": "track_required"}
    assert '#toasts' not in r.text and 'toast-err' not in r.text


def test_track_year_returns_row_fragment(store):
    iid, a = _seed_one_track(store)
    c = _client(store, lambda: {iid: FakeClient()})
    r = c.post(f"/playlist/{a}/track-year", data={"video_id": "v0", "year": "1991"})
    assert r.status_code == 200
    assert 'data-vid="v0"' in r.text and "1991" in r.text
    assert store.charts.playlist_tracks_detail(a)[0]["year"] == "1991"
    assert r.headers['hx-trigger'] == 'playlist-metadata-changed'


def test_track_title_updates_and_returns_row(store):
    iid, a = _seed_one_track(store)
    c = _client(store, lambda: {iid: FakeClient()})
    r = c.post(f"/playlist/{a}/track-title", data={"video_id": "v0", "title": "Fixed Title"})
    assert r.status_code == 200 and 'data-vid="v0"' in r.text and "Fixed Title" in r.text
    assert store.charts.playlist_tracks_detail(a)[0]["title"] == "Fixed Title"


def test_track_artist_updates_then_resets(store):
    iid, a = _seed_one_track(store)
    c = _client(store, lambda: {iid: FakeClient()})
    c.post(f"/playlist/{a}/track-artist", data={"video_id": "v0", "artist": "Fixed Artist"})
    assert store.charts.playlist_tracks_detail(a)[0]["artist"] == "Fixed Artist"
    r = c.post(f"/playlist/{a}/track-reset", data={"video_id": "v0", "field": "artist"})
    assert r.status_code == 200 and 'data-vid="v0"' in r.text
    assert store.charts.playlist_tracks_detail(a)[0]["artist"] == "X"   # original from _seed_one_track


def test_track_title_no_vid_rejects_without_toast(store):
    iid, a = _seed_one_track(store)
    c = _client(store, lambda: {iid: FakeClient()})
    r = c.post(f"/playlist/{a}/track-title", data={"title": "x"})
    assert r.status_code == 422 and r.headers.get("hx-reswap") == "none"
    assert r.json() == {"validation": "track_required"}
    assert '#toasts' not in r.text and 'toast-err' not in r.text


def test_track_row_uses_song_menu_for_metadata(store):
    iid, a = _seed_one_track(store)
    c = _client(store, lambda: {iid: FakeClient()})
    r = c.get(f"/playlist/{a}")
    assert 'Edit Metadata' in r.text
    assert f'data-play-playlist="{a}"' in r.text and 'data-play-index="0"' in r.text
    for inline_control in ('startEditTitle(', 'startEditArtist(', 'startEditYear(', 'class="editpen"'):
        assert inline_control not in r.text


def test_enrich_track_events_carry_rendered_row(store, monkeypatch):
    import json as _json
    import yt_playlist.providers.musicbrainz as mb
    from tests.conftest import only_provider
    monkeypatch.setattr(mb, "enrich_full",
                        lambda title, artist, *, observations=None, recording_id=None, credits=None: (["Rock"], "1998", None, [], []) if title == "S0"
                        else (None, None, None, [], []))
    iid, a = _seed_one_track(store)
    only_provider(store, "musicbrainz")
    c = _client(store, lambda: {iid: FakeClient()})
    jid = c.post(f"/playlist/{a}/enrich").json()["job_id"]
    with c.stream("GET", f"/playlist/enrich/events/{jid}") as st:
        body = "".join(st.iter_text())
    track_evs = [_json.loads(l[6:]) for l in body.splitlines()
                 if l.startswith("data: ") and '"type": "track"' in l]
    assert track_evs and all("row_html" in e for e in track_evs)     # server-rendered cell HTML
    hit = next(e for e in track_evs if e["video_id"] == "v0")
    assert 'class="srow"' in hit["row_html"] and "1998" in hit["row_html"]
    assert hit['year'] == '1998' and hit['genre'] == ''
    assert f'data-play-playlist="{a}"' in hit["row_html"] and 'data-play-index="0"' in hit["row_html"]


# --- remove track / reorder ---

def _seed_three(store):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PL1", "Mix", 3, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [store.tracks.upsert_track(f"v{i}", f"S{i}", "X", "Alb", 200, 1) for i in range(3)])
    fc = FakeClient(tracks={"PL1": [{"videoId": f"v{i}", "setVideoId": f"sv{i}"} for i in range(3)]})
    return iid, a, fc


def test_remove_track_returns_empty_and_drops_row(store):
    iid, a, fc = _seed_three(store)
    c = _client(store, lambda: {iid: fc})
    r = c.post(f"/playlist/{a}/remove-track", data={"video_id": "v1"})
    assert r.status_code == 200 and r.text == ""          # empty body -> htmx swaps the row out
    assert fc.removed == []
    assert [t["video_id"] for t in store.charts.playlist_tracks_detail(a)] == ["v0", "v2"]
    assert store.playlists.get_playlist(a).track_count == 2


def test_remove_track_from_liked_music_unlikes(store):
    # On the Liked Music (LM) list "remove" has no playlist item to delete. It unlikes the song.
    iid = store.accounts.upsert_account("main", None, True)
    lm = store.playlists.upsert_playlist(iid, "LM", "Liked Music", 1, "h", 1.0)
    store.playlists.set_playlist_tracks(lm, [store.tracks.upsert_track("v0", "S0", "X", "Alb", 200, 1)])
    fc = FakeClient(tracks={"LM": [{"videoId": "v0", "setVideoId": "sv0"}]})
    c = _client(store, lambda: {iid: fc})
    r = c.post(f"/playlist/{lm}/remove-track", data={"video_id": "v0"})
    assert r.status_code == 200 and r.text == ""           # empty body -> htmx swaps the row out
    assert fc.rated == [("v0", "INDIFFERENT")]              # unliked on YouTube
    assert fc.removed == []                                 # not a playlist-item removal
    ctx = c.app.state.ctx
    assert ctx.work.wait(5)
    while store.playback_feedback.pending():
        ctx.work.start_worker(ctx._apply_observations, name='apply confirmed unlike').result(timeout=5)
        assert ctx.work.wait(5)
    assert store.charts.playlist_tracks_detail(lm) == []           # dropped from local LM membership
    assert store.playlists.get_playlist(lm).track_count == 0


def test_remove_track_no_vid_rejects_without_toast(store):
    iid, a, fc = _seed_three(store)
    c = _client(store, lambda: {iid: fc})
    r = c.post(f"/playlist/{a}/remove-track", data={})
    assert r.status_code == 422 and r.headers.get("hx-reswap") == "none"
    assert r.json() == {"validation": "track_required"}
    assert '#toasts' not in r.text and 'toast-err' not in r.text
    assert store.playlists.get_playlist(a).track_count == 3         # nothing removed


def test_reorder_persists_and_returns_204(store):
    iid, a, fc = _seed_three(store)
    c = _client(store, lambda: {iid: fc})
    # move v2 before v0 (to the top): htmx swap="none" -> 204, order persisted server-side
    r = c.post(f"/playlist/{a}/reorder", data={"video_id": "v2", "before_video_id": "v0"})
    assert r.status_code == 204
    assert fc.edited == []
    assert [t["video_id"] for t in store.charts.playlist_tracks_detail(a)] == ["v2", "v0", "v1"]
    # move v2 to the end (empty successor -> bare setVideoId)
    assert c.post(f"/playlist/{a}/reorder", data={"video_id": "v2", "before_video_id": ""}).status_code == 204
    assert fc.edited == []
    assert [t["video_id"] for t in store.charts.playlist_tracks_detail(a)] == ["v0", "v1", "v2"]


# --- alternate versions: search (fragment) + add (form) ---

def test_alternates_renders_results_fragment(store):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PL1", "My Mix", 1, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [store.tracks.upsert_track("v0", "Song A", "Artist X", "Alb", 200, 1)])
    results = [
        {"videoId": "v0", "title": "Song A", "artists": [{"name": "Artist X"}], "duration_seconds": 200},
        {"videoId": "v1", "title": "Song A (Live)", "artists": [{"name": "Artist X"}], "duration": "4:10"},
        {"videoId": "v2", "title": "Song A (Remix)", "artists": [{"name": "DJ Z"}], "duration_seconds": 190},
    ]
    c = _client(store, lambda: {iid: FakeClient(search_results=results)})

    r = c.get(f"/playlist/{a}/alternates?video_id=v0")
    assert r.status_code == 200 and "<!doctype html>" not in r.text.lower()   # a fragment
    assert "Song A (Live)" in r.text and "Song A (Remix)" in r.text           # alternates rendered
    assert 'name="track"' in r.text and '"videoId": "v1"' in r.text           # checkbox carries track JSON
    assert "4:10" in r.text                                                    # duration formatted server-side
    assert '>Play</a>' not in r.text
    assert 'aria-label="Play Song A (Live)"' in r.text


def test_alternates_use_saved_source_times_without_waiting_for_video_details(store, monkeypatch):
    iid, pid = _seed_one_track(store)
    store.tracks.upsert_track('known', 'S0 (Live)', 'X', None, 257)
    store.tracks.upsert_track('search-time', 'S0 (Remix)', 'X', None, 300)
    fc = FakeClient(search_results=[
        {'videoId': 'known', 'title': 'S0 (Live)'},
        {'videoId': 'search-time', 'title': 'S0 (Remix)', 'duration_seconds': 190},
        {'videoId': 'unknown', 'title': 'S0 (Live)'},
    ])
    def unexpected_lookup(video):
        pytest.fail('The initial search must not wait for video details')
    monkeypatch.setattr(fc, 'get_song', unexpected_lookup)
    response = _client(store, lambda: {iid: fc}).get(f'/playlist/{pid}/alternates?video_id=v0')
    assert response.status_code == 200
    values = re.findall("name=\"track\"[^>]* value='([^']*)'", response.text)
    assert [(row['videoId'], row['duration']) for row in
            (json.loads(unescape(value)) for value in values)] == [
                ('known', 257), ('search-time', 190), ('unknown', None)]


def test_alternate_duration_reads_the_exact_video_and_playlist_account_without_saving(store, monkeypatch):
    iid, pid = _seed_one_track(store)
    store.tracks.upsert_track('other-version', 'S0 (Live)', 'X', None, 999)
    fc = FakeClient(song_durations={'requested-version': 257})
    calls = []
    original = fc.get_song
    monkeypatch.setattr(fc, 'get_song', lambda video: calls.append(video) or original(video))
    other = store.accounts.upsert_account('Other', None, False)
    client = _client(store, lambda: {iid: fc, other: FakeClient(song_durations={'requested-version': 999})})
    response = client.get(f'/playlist/{pid}/alternates/duration?video_id=requested-version')
    assert response.status_code == 200
    assert response.json() == {'video_id': 'requested-version', 'duration': 257}
    assert response.headers['cache-control'] == 'no-store'
    assert calls == ['requested-version']
    assert store.tracks.duration_for_video('requested-version') is None
    assert [row['video_id'] for row in store.charts.playlist_tracks_detail(pid)] == ['v0']
    assert fc.added == []


def test_alternate_duration_uses_the_saved_time_without_provider_work(store, monkeypatch):
    iid, pid = _seed_one_track(store)
    store.tracks.upsert_track('known', 'S0 (Live)', 'X', None, 257)
    fc = FakeClient()
    def unexpected_lookup(video):
        pytest.fail('A saved source duration needs no provider lookup')
    monkeypatch.setattr(fc, 'get_song', unexpected_lookup)
    response = _client(store, lambda: {iid: fc}).get(f'/playlist/{pid}/alternates/duration?video_id=known')
    assert response.status_code == 200
    assert response.json() == {'video_id': 'known', 'duration': 257}


@pytest.mark.parametrize('details', [None, {}, {'lengthSeconds': '257'},
    {'videoId': 'different-video', 'lengthSeconds': '257'},
    {'videoId': 'missing', 'lengthSeconds': 'not-a-time'},
    {'videoId': 'missing', 'lengthSeconds': '-1'},
    {'videoId': 'missing', 'lengthSeconds': '0'}])
def test_alternate_duration_unavailable_or_mismatched_metadata_stays_quiet(store, monkeypatch, details):
    iid, pid = _seed_one_track(store)
    fc = FakeClient(song_durations={'available': 300})
    original = fc.get_song
    monkeypatch.setattr(fc, 'get_song', lambda video:
        {'videoDetails': details} if video == 'missing' else original(video))
    client = _client(store, lambda: {iid: fc})
    missing = client.get(f'/playlist/{pid}/alternates/duration?video_id=missing')
    assert missing.status_code == 200 and missing.json() == {'video_id': 'missing', 'duration': None}
    available = client.get(f'/playlist/{pid}/alternates/duration?video_id=available')
    assert available.status_code == 200 and available.json() == {'video_id': 'available', 'duration': 300}
    assert [row['video_id'] for row in store.charts.playlist_tracks_detail(pid)] == ['v0']


def test_alternate_duration_disconnected_account_returns_only_validation(store):
    _, pid = _seed_one_track(store)
    response = _client(store, lambda: {}).get(f'/playlist/{pid}/alternates/duration?video_id=missing')
    assert response.status_code == 422
    assert response.json() == {'validation': 'playlist_account_disconnected'}


def test_add_tracks_appends_and_refreshes(store):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PL1", "My Mix", 1, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [store.tracks.upsert_track("v0", "Song A", "Artist X", "Alb", 200, 1)])
    fc = FakeClient()
    c = _client(store, lambda: {iid: fc})

    chosen = [json.dumps({"videoId": "v1", "title": "Song A (Live)", "artist": "Artist X", "duration": 250}),
              json.dumps({"videoId": "v2", "title": "Song A (Remix)", "artist": "DJ Z", "duration": 190})]
    r = c.post(f"/playlist/{a}/add-tracks", data={"track": chosen})
    assert _refreshes(r)
    assert [t["video_id"] for t in store.charts.playlist_tracks_detail(a)] == ["v0", "v1", "v2"]
    assert store.playlists.get_playlist(a).track_count == 3 and fc.added == []


def test_add_tracks_backfills_duration_for_known_trackless_time(store):
    # Regression for #26: an alternate that's already in the store with no duration (e.g. previously
    # seen via plays/history sync, which inserts duration_s=None) must get its time filled in when
    # added via "find alternate version". Otherwise the playlist row shows a blank time.
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PL1", "My Mix", 1, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [store.tracks.upsert_track("v0", "Song A", "Artist X", "Alb", 200, 1)])
    store.tracks.upsert_track("v1", "Song A (Live)", "Artist X", "Alb", None, 1)   # known, but no duration yet
    c = _client(store, lambda: {iid: FakeClient()})
    track = json.dumps({"videoId": "v1", "title": "Song A (Live)", "artist": "Artist X", "duration": 250})
    assert _refreshes(c.post(f"/playlist/{a}/add-tracks", data={"track": track}))
    row = next(t for t in store.charts.playlist_tracks_detail(a) if t["video_id"] == "v1")
    assert row["duration"] == 250


def test_add_tracks_fetches_missing_duration_for_fresh_track(store):
    # #26: a *new* alternate whose search result carried no time (YouTube's unfiltered search often
    # omits it) gets its real duration fetched at add-time, so the playlist row isn't left blank.
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PL1", "My Mix", 1, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [store.tracks.upsert_track("v0", "Song A", "Artist X", "Alb", 200, 1)])
    fc = FakeClient(song_durations={"v1": 273})           # get_song knows v1's time
    c = _client(store, lambda: {iid: fc})
    # the posted track has duration omitted entirely (mirrors a duration-less search hit)
    track = json.dumps({"videoId": "v1", "title": "Song A (Live)", "artist": "Artist X"})
    assert _refreshes(c.post(f"/playlist/{a}/add-tracks", data={"track": track}))
    row = next(t for t in store.charts.playlist_tracks_detail(a) if t["video_id"] == "v1")
    assert row["duration"] == 273


def test_add_tracks_preserves_album_browse(store):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PL1", "Mix", 0, "h", 1.0)
    c = _client(store, lambda: {iid: FakeClient()})
    track = {"videoId": "v9", "title": "T", "artist": "A", "album": "The Album",
             "album_browse": "MPREb_123", "duration": 200, "thumbnail": ""}
    assert _refreshes(c.post(f"/playlist/{a}/add-tracks", data={"track": json.dumps(track)}))
    assert store.charts.playlist_tracks_detail(a)[0]["album_browse"] == "MPREb_123"


def test_add_tracks_inserts_below_anchor(store):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PL1", "Mix", 2, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [store.tracks.upsert_track("v0", "Song A", "X", "Alb", 200, 1),
                                  store.tracks.upsert_track("v1", "Song B", "Y", "Alb", 200, 1)])
    # the fake client must materialize the added track (with a setVideoId) so the post-add reorder can
    # find its handle and move it into place, mirroring how YouTube reports the new item.
    fc = FakeClient(tracks={"PL1": [{"videoId": "v0", "setVideoId": "sv0"},
                                    {"videoId": "v1", "setVideoId": "sv1"}]},
                    catalog={"v9": {"videoId": "v9", "setVideoId": "sv9"}})
    c = _client(store, lambda: {iid: fc})
    track = json.dumps({"videoId": "v9", "title": "Song A (Live)", "artist": "X"})
    r = c.post(f"/playlist/{a}/add-tracks", data={"track": track, "after_video_id": "v0"})
    assert _refreshes(r)
    # v9 lands directly below the anchor v0, not at the end
    assert [t["video_id"] for t in store.charts.playlist_tracks_detail(a)] == ["v0", "v9", "v1"]
    assert fc.edited == []


def test_add_tracks_inserts_below_anchor_before_remote_indexing(store, monkeypatch):
    # A local edit keeps its order even while YouTube has not indexed the new video.
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PL1", "Mix", 2, "h", 1.0)
    seed_publication_subjects(store, [
        dict(key='song a|x', video_id='v0', title='Song A', artist='X', album='Alb', duration_s=200),
        dict(key='song b|y', video_id='v1', title='Song B', artist='Y', album='Alb', duration_s=200),
        dict(key='song a (live)|x', video_id='v9', title='Song A (Live)', artist='X', duration_s=250),
    ], unowned={'song a (live)|x'})
    entries = store.tracks.track_ids_for_videos(['v0', 'v1', 'v9'])
    store.playlists.set_playlist_tracks(a, [entries['v0'], entries['v1']])

    def known_track(video_id, *args, **kwargs):
        entry = entries[video_id]
        store.tracks.add_library_membership(entry, now=None)
        return entry

    monkeypatch.setattr(store.tracks, 'upsert_track', known_track)
    # The fake provider has only the old tracks; local order must still be complete.
    fc = FakeClient(tracks={"PL1": [{"videoId": "v0", "setVideoId": "sv0"},
                                    {"videoId": "v1", "setVideoId": "sv1"}]})
    c = _client(store, lambda: {iid: fc})
    track = json.dumps({"videoId": "v9", "title": "Song A (Live)", "artist": "X", "duration": 250})
    r = c.post(f"/playlist/{a}/add-tracks", data={"track": track, "after_video_id": "v0"})
    assert _refreshes(r)
    assert [t["video_id"] for t in store.charts.playlist_tracks_detail(a)] == ["v0", "v9", "v1"]
    assert [t["videoId"] for t in fc._tracks["PL1"]] == ["v0", "v1"]
    assert fc.added == []
    assert "Retry placement" not in c.get(f"/playlist/{a}").text


def test_add_tracks_empty_rejects_without_toast(store):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PL1", "Mix", 0, "h", 1.0)
    c = _client(store, lambda: {iid: FakeClient()})
    r = c.post(f"/playlist/{a}/add-tracks", data={})
    assert r.status_code == 422 and r.headers.get("hx-reswap") == "none"
    assert r.json() == {"validation": "playlist_tracks_required"}
    assert '#toasts' not in r.text and 'toast-err' not in r.text
    assert store.playlists.get_playlist(a).track_count == 0


def test_add_tracks_with_anchor_records_alt_version_event(store):
    # #95: picking an alternate version off the alternates modal is the user saying "these two are
    # the same song to me" - future dedupe/preference evidence. after_video_id is only ever set by
    # that modal's form (alternates_results.html), so it doubles as "this really is a swap".
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PL1", "Mix", 1, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [store.tracks.upsert_track("v0", "Song A", "Artist X", "Alb", 200, 1)])
    c = _client(store, lambda: {iid: FakeClient()})

    track = json.dumps({"videoId": "v1", "title": "Song A (Live)", "artist": "Artist X", "duration": 250})
    r = c.post(f"/playlist/{a}/add-tracks", data={"track": track, "after_video_id": "v0"})

    assert _refreshes(r)
    events = store.player_events.player_events_since(0, kind="alt_version")
    assert len(events) == 1
    e = events[0]
    assert e["video_id"] == "v1" and e["playlist_ytm_id"] == "PL1"
    assert json.loads(e["payload"]) == {"old": "v0", "new": "v1"}


def test_add_tracks_with_anchor_records_one_event_per_chosen_version(store):
    # multiple versions checked in the modal at once still each get their own old/new row.
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PL1", "Mix", 1, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [store.tracks.upsert_track("v0", "Song A", "Artist X", "Alb", 200, 1)])
    c = _client(store, lambda: {iid: FakeClient()})

    chosen = [json.dumps({"videoId": "v1", "title": "Song A (Live)", "artist": "Artist X", "duration": 250}),
              json.dumps({"videoId": "v2", "title": "Song A (Remix)", "artist": "DJ Z", "duration": 190})]
    r = c.post(f"/playlist/{a}/add-tracks", data={"track": chosen, "after_video_id": "v0"})

    assert _refreshes(r)
    events = store.player_events.player_events_since(0, kind="alt_version")
    assert {(e["video_id"], json.loads(e["payload"])["new"]) for e in events} == {("v1", "v1"), ("v2", "v2")}
    assert all(json.loads(e["payload"])["old"] == "v0" for e in events)


def test_add_tracks_without_anchor_does_not_record_alt_version_event(store):
    # a plain "add from suggestions" (no after_video_id) is not an alternate-version swap.
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PL1", "Mix", 0, "h", 1.0)
    c = _client(store, lambda: {iid: FakeClient()})

    track = json.dumps({"videoId": "v9", "title": "T", "artist": "A", "duration": 200})
    assert _refreshes(c.post(f"/playlist/{a}/add-tracks", data={"track": track}))
    assert store.player_events.player_events_since(0, kind="alt_version") == []


def test_add_tracks_with_anchor_records_only_newly_added_versions(store):
    iid = store.accounts.upsert_account("main", None, True)
    pid = store.playlists.upsert_playlist(iid, "PL1", "Mix", 2, "h", 1.0)
    store.playlists.set_playlist_tracks(pid, [
        store.tracks.upsert_track("v0", "Song A", "Artist X", "Alb", 200, 1),
        store.tracks.upsert_track("v1", "Song A (Live)", "Artist X", "Alb", 250, 1),
    ])
    client = _client(store, lambda: {iid: FakeClient()})
    chosen = [json.dumps({"videoId": "v1", "title": "Song A (Live)", "artist": "Artist X", "duration": 250}),
              json.dumps({"videoId": "v2", "title": "Song A (Remix)", "artist": "DJ Z", "duration": 190})]

    for _ in range(2):
        assert _refreshes(client.post(f"/playlist/{pid}/add-tracks", data={
            "track": chosen, "after_video_id": "v0"}))

    events = store.player_events.player_events_since(0, kind="alt_version")
    assert len(events) == 1
    assert events[0]["account_id"] == iid and events[0]["playlist_ytm_id"] == "PL1"
    assert events[0]["video_id"] == "v2" and events[0]["at"] == 1.0
    assert json.loads(events[0]["payload"]) == {"old": "v0", "new": "v2"}


def test_track_alternates_renders_collection_bookmark_without_alt_version(store):
    class AlternateCatalog(FakeClient):
        def search(self, query, filter=None, **kwargs):
            if filter == 'songs':
                return []
            if filter in (None, 'videos'):
                return [{
                    'videoId': 'altvid00001', 'title': 'Song A (Live)',
                    'artists': [{'name': 'Artist X', 'id': 'UCx'}],
                    'album': {'name': 'Live Album', 'id': 'MPRElive'},
                    'duration': '4:10', 'resultType': 'video',
                    'thumbnails': [{'url': 'https://example.com/alt.jpg'}],
                }]
            return []

    iid = store.accounts.upsert_account("main", None, True)
    store.tracks.upsert_track("v0000000001", "Song A", "Artist X", "Alb", 200, 1)
    rec_id = store.tracks.recording_for_source("v0000000001")
    c = _client(store, lambda: {iid: AlternateCatalog()})
    for url in ("/track/v0000000001/alternates", f"/track/recording/{rec_id}/alternates"):
        r = c.get(url)
        assert r.status_code == 200
        assert 'id="alt-results"' in r.text
        assert 'class="alt-collection"' in r.text
        assert 'Song A (Live)' in r.text
        assert 'class="pl-play"' in r.text
        assert 'class="alt-title"' in r.text
        assert 'tcSongBookmark(' in r.text
        assert 'name="track"' not in r.text

    dur = c.get("/track/alternates/duration?video_id=v0000000001")
    assert dur.status_code == 200 and dur.json() == {'video_id': 'v0000000001', 'duration': 200}

    # Collection toggle works directly for video alternates without feedbackTokens, removes cleanly,
    # respects retained playlist ownership, and records zero alt_version or search_choices links.
    added = c.post("/track/collection", json={
        "video_id": "altvid00001", "saved": True, "title": "Song A (Live)",
        "artist": "Artist X", "album": "Live Album", "duration_s": 250,
    })
    assert added.status_code == 200
    assert added.json() == {'video_id': 'altvid00001', 'state': 'saved', 'owned': True, 'can_remove': True}
    assert store.tracks.song_library_membership("altvid00001")['owned'] is True

    removed = c.post("/track/collection", json={"video_id": "altvid00001", "saved": False})
    assert removed.status_code == 200
    assert removed.json() == {'video_id': 'altvid00001', 'state': 'removed', 'owned': False, 'can_remove': False}
    assert store.tracks.song_library_membership("altvid00001")['owned'] is False

    pid = store.playlists.upsert_playlist(iid, "PLret", "Retained", 1, "h", 1.0)
    store.playlists.set_playlist_tracks(pid, [store.tracks.recording_for_source("v0000000001")])
    retained_res = c.post("/track/collection", json={"video_id": "v0000000001", "saved": False})
    assert retained_res.status_code == 200
    assert retained_res.json() == {'video_id': 'v0000000001', 'state': 'saved', 'owned': True, 'can_remove': False}

    # Optional tokens mirror asynchronously without blocking Collection save.
    mirrored = []
    alt_client = AlternateCatalog()
    alt_client.edit_song_library_status = lambda tokens: (mirrored.append(tokens), {'feedbackResponses': [{'isProcessed': True}]})[1]
    c_mirror = _client(store, lambda: {iid: alt_client})
    tok_res = c_mirror.post("/track/collection", json={
        "video_id": "altvid00002", "saved": True, "title": "Song A (Dub)", "artist": "Artist X", "add_token": "tok-add",
    })
    assert tok_res.status_code == 200 and tok_res.json()['owned'] is True
    assert store.player_events.player_events_since(0, kind="alt_version") == []


# --- Last.fm API key ---

def test_lastfm_key_saved_via_form(store, monkeypatch, tmp_path):
    import yt_playlist.providers.lastfm as lf
    monkeypatch.delenv("LASTFM_API_KEY", raising=False)
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PL1", "Mix", 1, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [store.tracks.upsert_track("v0", "S", "X", "Al", 200, 1)])
    c = _client(store, lambda: {iid: FakeClient()})

    assert lf.api_key(store) is None
    assert 'providerKey(false, "/settings/lastfm-key", "key")' in c.get('/setup?tab=enrichment').text
    r = c.post("/settings/lastfm-key", data={"key": " abc123 "})
    assert r.status_code == 204
    assert store.settings.get_setting("lastfm_api_key") == "abc123" and lf.api_key(store) == "abc123"
    assert 'providerKey(true, "/settings/lastfm-key", "key")' in c.get('/setup?tab=enrichment').text


def test_discogs_token_saved_in_setup_without_exposing_it(store, monkeypatch, tmp_path):
    from yt_playlist.providers import discogs
    monkeypatch.delenv('DISCOGS_TOKEN', raising=False)
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path))
    client = _client(store, lambda: {})
    html = client.get('/setup?tab=enrichment').text
    assert 'providerKey(false, "/settings/discogs-token", "token")' in html
    assert 'settings/developers' in html
    assert client.post('/settings/discogs-token', data={'key': '   '}).status_code == 400
    assert client.post('/settings/discogs-token', data={'key': ' personal-token '}).status_code == 204
    assert discogs.token(store) == 'personal-token'
    html = client.get('/setup?tab=enrichment').text
    assert 'providerKey(true, "/settings/discogs-token", "token")' in html
    assert 'personal-token' not in html


def test_generated_playlist_shows_feedback_control_panel(store):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.tracks.upsert_track("v1", "A", "ArtA", None, None)
    store.tracks.set_track_genre(a, "Techno"); store.tracks.set_track_year(a, "1995")
    pid = store.playlists.upsert_playlist(iid, "PLG", "Gen", 1, "h", 0.0)
    store.playlists.set_playlist_tracks(pid, [a])
    store.playlists.set_playlist_group("PLG", "Generated")          # mark it generated
    store.playlists.mark_generated_playlist('PLG')
    c = _client(store, lambda: {iid: FakeClient()})
    html = c.get(f"/playlist/{pid}").text
    assert 'id="fb-' in html                              # the feedback control panel
    assert "More like this" in html and "Less like this" in html
    assert "a lot" not in html.lower().split("landing")[-1][:80]   # no intensity checkbox near the buttons
    assert "Detailed feedback" in html                   # advanced disclosure
    assert "By genre" in html and "By era" in html       # facet levers (no 'By track' in the panel)
    assert "More like this" in html                      # per-track feedback moved INTO the track listing
    assert "/recs/mood" in html                          # feeds the transient model


def test_non_generated_playlist_has_no_feedback_panel(store):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.tracks.upsert_track("v1", "A", "ArtA", None, None)
    pid = store.playlists.upsert_playlist(iid, "PLN", "Normal", 1, "h", 0.0)
    store.playlists.set_playlist_tracks(pid, [a])
    c = _client(store, lambda: {iid: FakeClient()})
    html = c.get(f"/playlist/{pid}").text
    assert 'id="fb-' not in html                          # panel only on Generated playlists
    assert '"mood_key": ""' in html                     # shared menu gets no mood actions here


def test_generated_playlist_unenriched_nudges_to_enrich(store):
    # A "Fresh songs" generated playlist with untagged tracks: Detailed feedback still shows, but
    # explains there are no genre/era levers until you enrich (the 531 confusion).
    iid = store.accounts.upsert_account("main", None, True)
    a = store.tracks.upsert_track("v1", "Fresh", "NewArtist", None, None)   # no genre, no year
    pid = store.playlists.upsert_playlist(iid, "PLF", "Fresh songs", 1, "h", 0.0)
    store.playlists.set_playlist_tracks(pid, [a])
    store.playlists.set_playlist_group("PLF", "Generated")
    store.playlists.mark_generated_playlist('PLF')
    c = _client(store, lambda: {iid: FakeClient()})
    html = c.get(f"/playlist/{pid}").text
    assert "Detailed feedback" in html                   # the section is shown, not hidden
    assert "enrich it" in html.lower()                   # ...with a nudge to enrich
    assert "By genre" not in html                        # no empty levers


def test_generated_feedback_fragment_tracks_metadata_changes(store):
    iid, pid = _seed_one_track(store)
    store.playlists.mark_generated_playlist('PL1')
    c = _client(store, lambda: {iid: FakeClient()})
    initial = c.get(f'/playlist/{pid}/cells').json()['feedback_version']
    fragment = c.get(f'/playlist/{pid}/feedback-facets')
    assert fragment.status_code == 200
    assert f'data-metadata-version="{initial}"' in fragment.text
    assert 'These tracks need genre and release-year information.' in fragment.text

    tid = store.charts.playlist_tracks_detail(pid)[0]['track_id']
    store.tracks.set_track_genre(tid, 'Techno')
    store.tracks.set_track_year(tid, '1995')
    current = c.get(f'/playlist/{pid}/cells').json()
    assert current['pending'] == 0
    assert current['feedback_version'] != initial
    fragment = c.get(f'/playlist/{pid}/feedback-facets')
    assert f'data-metadata-version="{current["feedback_version"]}"' in fragment.text
    assert 'More techno' in fragment.text and 'More 1990s' in fragment.text
    assert 'These tracks need' not in fragment.text
    assert '<!doctype html>' not in fragment.text.lower()
    assert 'class="mood-label"' not in fragment.text  # keep the containing panel and its state
    assert c.get(f'/playlist/{pid}/cells').json()['feedback_version'] == current['feedback_version']


def test_feedback_fragment_requires_generated_playlist(store):
    iid, pid = _seed_one_track(store)
    c = _client(store, lambda: {iid: FakeClient()})
    assert c.get(f'/playlist/{pid}/feedback-facets').status_code == 404
    assert c.get('/playlist/999999/feedback-facets').status_code == 404


def test_generated_playlist_shows_stored_recipe(store):
    # Even an un-tagged "Fresh songs" playlist surfaces HOW it was made (the 531 fix at the root).
    iid = store.accounts.upsert_account("main", None, True)
    a = store.tracks.upsert_track("v1", "Fresh", "NewArtist", None, None)   # no genre/year tags
    pid = store.playlists.upsert_playlist(iid, "PLF", "Fresh songs - June 21 2026 #1", 1, "h", 0.0)
    store.playlists.set_playlist_tracks(pid, [a])
    store.playlists.set_playlist_group("PLF", "Generated")
    store.playlists.mark_generated_playlist('PLF')
    store.playlist_recipes.set_recipe("PLF", {"model": "fresh", "facets": {"genres": ["house"], "eras": ["2010"]},
                             "dj": {"stickiness": 0.8}}, now=1.0)
    c = _client(store, lambda: {iid: FakeClient()})
    html = c.get(f"/playlist/{pid}").text
    assert "Made from" in html and "house" in html and "2010s" in html   # the recipe, not track tags
    assert "smooth segues" not in html                                   # stickiness chip removed; journeys govern ordering
