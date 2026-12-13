"""Contract tests for the htmx Playlists bulk actions (/playlists/copy|group|delete).

The bulk routes now do their store/YouTube work and return an empty 200 with
HX-Refresh: true (htmx then does a full page reload, parity with the old
location.reload()), instead of the old JSON payloads. Fast TestClient assertions
on the header + the store mutation.

Store-mutation coverage moved here from the JSON-based test_web.py tests
(test_playlists_group_and_delete / _copy_and_copy_merge / _delete_hides_system).
"""
from contextlib import ExitStack

import pytest

from yt_playlist.rec import actions
from yt_playlist.rec.actions import CLEANUP_SURFACE
from yt_playlist.controllers.youtube.playlist_deletion import queued_playlist_deletions, run_playlist_delete
from yt_playlist.web.background_jobs import BackgroundJobs
from tests.conftest import FakeClient, _track
from tests.template_support import playlist_rows
from tests.recommendation_support import seed_publication_subjects
from tests.store_fixture_support import native_sql_calls, without_query_timing
from tests.web_support import _client, make_client


@pytest.fixture(autouse=True)
def playlist_clients(monkeypatch, store):
    """Enter every TestClient so lifespan shutdown drains workers before Store/tmp_path teardown."""
    with ExitStack() as clients:
        def client(store, provider, **kwargs):
            return clients.enter_context(make_client(store, provider, **kwargs))

        monkeypatch.setattr(f'{__name__}._client', client)
        yield




def _refreshes(r):
    return r.status_code == 200 and (r.headers.get("hx-refresh") == "true" or
                                    r.headers.get("hx-redirect", "").startswith("/playlists?result="))


def test_group_assigns_and_refreshes(store):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PLA", "Alpha", 1, "h", 1.0)
    b = store.playlists.upsert_playlist(iid, "PLB", "Beta", 1, "h", 1.0)
    c = _client(store, lambda: {iid: FakeClient()})

    r = c.post("/playlists/group", data={"ids": f"{a},{b}", "name": "Faves"})
    assert _refreshes(r)
    assert r.text == ""                                # no JSON body, htmx just reloads
    assert store.playlists.get_playlist_groups() == {"PLA": "Faves", "PLB": "Faves"}


def test_delete_removes_and_refreshes(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    # Drive the queued deletion explicitly below without background deletion racing the check.
    monkeypatch.setattr(BackgroundJobs, "_delete", lambda self: None)
    monkeypatch.setattr(BackgroundJobs, "_recheck", lambda self: None)
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PLA", "Alpha", 1, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [store.tracks.upsert_track("v1", "S", "X", None, None, 1)])
    fc = FakeClient(tracks={"PLA": [_track("v1", "S", "X")]})
    c = _client(store, lambda: {iid: fc})

    r = c.post("/playlists/delete", data={"ids": str(a)})
    assert _refreshes(r)
    assert store.playlists.get_playlist(a) is not None
    assert "PLA" in store.playlists.get_hidden_playlists()
    assert fc.deleted == []
    [action_id] = queued_playlist_deletions(store)
    run_playlist_delete(store, action_id, {iid: fc}, 1.0)
    assert store.playlists.get_playlist(a) is None and fc.deleted == ["PLA"]


def test_delete_refreshes_cached_cleanup_summary(store, monkeypatch, tmp_path):
    # Two identical playlists are a pending cleanup (exact duplicates); the home card reads a
    # CACHED count/thumbnails. Deleting one must refresh that cache so the card's pending-cleanup
    # icons involving the deleted playlist disappear (issue #73).
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    monkeypatch.setattr(BackgroundJobs, "_delete", lambda self: None)
    monkeypatch.setattr(BackgroundJobs, "_recheck", lambda self: None)
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PLA", "Rock", 4, "h", 1.0)
    b = store.playlists.upsert_playlist(iid, "PLB", "Rock copy", 4, "h", 1.0)
    t = [store.tracks.upsert_track(f"v{i}", f"S{i}", "X", None, None, 1) for i in range(4)]
    store.playlists.set_playlist_tracks(a, t)
    store.playlists.set_playlist_tracks(b, t)
    actions.refresh_cleanup(store, 1.0)
    assert store.rec_proposals.get_proposals(CLEANUP_SURFACE)["count"] == 2      # both dupes pending
    fc = FakeClient(tracks={"PLA": [_track(f"v{i}", f"S{i}", "X") for i in range(4)]})
    c = _client(store, lambda: {iid: fc})
    scheduled = []
    monkeypatch.setattr(c.app.state.ctx.rec_worker, "trigger_cleanup_refresh", lambda: scheduled.append("cleanup"))

    r = c.post("/playlists/delete", data={"ids": str(a)})
    assert _refreshes(r)
    assert scheduled == ["cleanup"]
    assert "PLA" in store.playlists.get_hidden_playlists()
    actions.refresh_cleanup(store, 1.0)  # the scheduled background projection
    assert store.rec_proposals.get_proposals(CLEANUP_SURFACE)["count"] == 0      # survivor is no longer a dupe
    [action_id] = queued_playlist_deletions(store)
    run_playlist_delete(store, action_id, {iid: fc}, 1.0)
    assert store.playlists.get_playlist(a) is None


def test_delete_hides_system_playlist_and_refreshes(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid = store.accounts.upsert_account("main", None, True)
    lm = store.playlists.upsert_playlist(iid, "LM", "Liked Music", 1, "h", 1.0)   # undeletable system playlist
    store.playlists.set_playlist_tracks(lm, [store.tracks.upsert_track("v1", "S", "X", None, None, 1)])
    c = _client(store, lambda: {iid: FakeClient()})

    r = c.post("/playlists/delete", data={"ids": str(lm)})
    assert _refreshes(r)
    assert store.playlists.get_playlist(lm) is not None          # survives on YouTube
    assert f"@account:{iid}:LM" in store.playlists.get_hidden_playlists()


def test_copy_creates_playlist_and_refreshes(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PLA", "Rock", 2, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [store.tracks.upsert_track("v0", "S0", "X", None, None, 1,
                                                     thumbnail="https://example.com/song.jpg"),
                                  store.tracks.upsert_track("v1", "S1", "X", None, None, 1)])
    fc = FakeClient(tracks={"PLA": [_track("v0", "S0", "X"), _track("v1", "S1", "X")]})
    c = _client(store, lambda: {iid: fc})

    r = c.post("/playlists/copy", data={"ids": str(a), "name": "Rock Copy"})
    assert _refreshes(r)
    copied = next(p for p in store.playlists.get_playlists() if p.title == "Rock Copy")
    assert copied.thumbnail == "https://example.com/song.jpg"
    action = next(a for a in store.actions.get_actions() if a.kind == "copy_playlist")
    log = c.get("/actions")
    assert log.status_code == 200
    assert 'copied “Rock” to “Rock Copy”' in log.text
    assert f'action="/undo/{action.id}"' in log.text
    # The existing Action Log control must undo the saved local copy without
    # waiting for a mirror or deleting anything from the source playlist.
    assert c.post(f"/undo/{action.id}").status_code == 200
    assert store.actions.get_action(action.id).status == "undone"
    assert store.playlists.get_playlist(copied.id) is None
    assert store.playlists.get_playlist(a).track_count == 2
    assert not fc.created and not fc.deleted


def test_copy_merge_unions_tracks_and_refreshes(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PLA", "Rock", 2, "h", 1.0)
    b = store.playlists.upsert_playlist(iid, "PLB", "Pop", 2, "h", 1.0)
    t = [store.tracks.upsert_track(f"v{i}", f"S{i}", "X", None, None, 1) for i in range(3)]
    store.playlists.set_playlist_tracks(a, [t[0], t[1]]); store.playlists.set_playlist_tracks(b, [t[1], t[2]])
    fc = FakeClient(tracks={"PLA": [_track("v0", "S0", "X"), _track("v1", "S1", "X")],
                            "PLB": [_track("v1", "S1", "X"), _track("v2", "S2", "X")]})
    c = _client(store, lambda: {iid: fc})

    r = c.post("/playlists/copy", data={"ids": f"{a},{b}", "name": "Combined"})
    assert _refreshes(r)
    combined = next(p for p in store.playlists.get_playlists() if p.title == "Combined")
    assert combined.track_count == 3                   # union of v0,v1,v2


def test_copy_into_appends_union_skipping_dupes(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid = store.accounts.upsert_account("main", None, True)
    src = store.playlists.upsert_playlist(iid, "PLA", "Rock", 2, "h", 1.0)
    dst = store.playlists.upsert_playlist(iid, "PLB", "Dest", 1, "h", 1.0)
    t = [store.tracks.upsert_track(f"v{i}", f"S{i}", "X", None, None, 1) for i in range(3)]
    store.playlists.set_playlist_tracks(src, [t[0], t[1], t[2]])
    store.playlists.set_playlist_tracks(dst, [t[1]])             # v1 already in the destination
    fc = FakeClient(tracks={"PLA": [_track("v0", "S0", "X"), _track("v1", "S1", "X"), _track("v2", "S2", "X")],
                            "PLB": [_track("v1", "S1", "X")]})
    c = _client(store, lambda: {iid: fc})

    r = c.post("/playlists/copy-into", data={"ids": str(src), "target": str(dst)})
    assert _refreshes(r)
    assert store.playlists.get_playlist_track_ids(dst) == [t[1], t[0], t[2]]   # existing kept, v0/v2 appended
    assert fc.added == []  # the mirror follows the local edit in background


def test_copy_into_requires_a_destination(store):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PLA", "Rock", 1, "h", 1.0)
    c = _client(store, lambda: {iid: FakeClient()})

    r = c.post("/playlists/copy-into", data={"ids": str(a), "target": ""})
    assert r.status_code == 422 and r.json() == {"validation": "playlist_destination_required"}
    assert r.headers.get("hx-reswap") == "none" and "#toasts" not in r.text


def test_copy_into_rejects_system_target(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid = store.accounts.upsert_account("main", None, True)
    src = store.playlists.upsert_playlist(iid, "PLA", "Rock", 1, "h", 1.0)
    lm = store.playlists.upsert_playlist(iid, "LM", "Liked Music", 0, "h", 1.0)   # system playlist
    store.playlists.set_playlist_tracks(src, [store.tracks.upsert_track("v0", "S0", "X", None, None, 1)])
    c = _client(store, lambda: {iid: FakeClient()})

    r = c.post("/playlists/copy-into", data={"ids": str(src), "target": str(lm)})
    assert r.status_code == 422 and r.json() == {"validation": "playlist_regular_required"}
    assert r.headers.get("hx-reswap") == "none" and "#toasts" not in r.text


def test_copy_into_cross_account_target_preserves_local_copy(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    a = store.accounts.upsert_account("main", None, True)
    b = store.accounts.upsert_account("alt", "BA", False)             # a second account
    src = store.playlists.upsert_playlist(a, "PLA", "Rock", 1, "h", 1.0)         # source on account A
    dst = store.playlists.upsert_playlist(b, "PLB", "Dest", 0, "h", 1.0)         # target on account B
    store.playlists.set_playlist_tracks(src, [store.tracks.upsert_track("v0", "S0", "X", None, None, 1)])
    c = _client(store, lambda: {a: FakeClient(), b: FakeClient()})

    r = c.post("/playlists/copy-into", data={"ids": str(src), "target": str(dst)})
    assert _refreshes(r)
    assert store.playlists.get_playlist_track_ids(dst) == store.playlists.get_playlist_track_ids(src)


def test_promote_moves_playlist_out_of_generated(store):
    from yt_playlist.library import playlist_metadata

    iid = store.accounts.upsert_account("main", None, True)
    pid = store.playlists.upsert_playlist(iid, "PLG", "Gen Mix", 3, "h", 0.0)
    store.playlists.set_playlist_group("PLG", "Generated")
    store.playlists.mark_generated_playlist('PLG')
    assert store.playlists.get_playlist_groups().get("PLG") == "Generated"
    client = FakeClient()
    c = _client(store, lambda: {iid: client})
    r = c.post(f"/playlist/{pid}/promote")
    assert r.status_code == 200 and r.headers.get("hx-refresh") == "true"
    assert store.playlists.get_playlist_groups().get("PLG", "") != "Generated"   # graduated out of quarantine
    # Other installs learn promotion from the remote description too.
    assert client.edited == [("PLG", {"description": playlist_metadata.PROMOTED_DESCRIPTION})]
    assert not playlist_metadata.is_generated_description(playlist_metadata.PROMOTED_DESCRIPTION)


def test_promote_still_works_when_youtube_refuses_the_edit(store):
    """Best-effort upstream: the local promotion is the user's decision either way."""
    class Refuses(FakeClient):
        def edit_playlist(self, playlistId, **kw):
            raise RuntimeError("nope")

    iid = store.accounts.upsert_account("main", None, True)
    pid = store.playlists.upsert_playlist(iid, "PLG", "Gen Mix", 3, "h", 0.0)
    store.playlists.set_playlist_group("PLG", "Generated")
    store.playlists.mark_generated_playlist('PLG')

    c = _client(store, lambda: {iid: Refuses()})
    r = c.post(f"/playlist/{pid}/promote")

    assert r.status_code == 200
    assert store.playlists.get_playlist_groups().get("PLG", "") != "Generated"


def test_playlist_rows_use_song_artwork_when_no_cover_is_available(
        store, native_sql_calls, without_query_timing):
    import json
    import re

    iid = store.accounts.upsert_account("main", None, True)
    cover = "https://example.com/cover.jpg"
    first = "https://example.com/first.jpg"
    second = "https://example.com/second.jpg"
    subjects = [('none', 'No art', None), ('blank', 'Blank art', ''),
                ('a', 'First art', first), ('b', 'Second art', second)]
    seed_publication_subjects(store, [dict(key=title.lower() + '|artist', video_id=video,
        title=title, artist='Artist', thumbnail=thumbnail) for video, title, thumbnail in subjects])
    entries = store.tracks.track_ids_for_videos(video for video, _title, _thumbnail in subjects)
    no_art, blank_art, a, b = [entries[video] for video, _title, _thumbnail in subjects]
    playlists = {}
    for ytm, thumbnail in (("new", None), ("generated", ""), ("covered", cover), ("empty", None)):
        pid = store.playlists.upsert_playlist(iid, ytm, ytm, 0, "", 1, thumbnail=thumbnail, created_at=1)
        playlists[ytm] = pid
        if ytm != "empty":
            store.playlists.set_playlist_tracks(pid, [no_art, blank_art, a, b])
    store.playlists.set_playlist_group("generated", "Generated")
    store.playlists.mark_generated_playlist('generated')
    client = _client(store, lambda: {iid: FakeClient()})

    def rows():
        response = client.get("/playlists")
        assert response.status_code == 200
        return {row["ytm"]: row for row in playlist_rows(response.text)}

    initial = rows()
    assert initial["new"]["is_new"] is True
    assert initial["new"]["thumbnail"] == first
    assert initial["generated"]["thumbnail"] == first
    assert initial["covered"]["thumbnail"] == cover
    assert initial["empty"]["thumbnail"] is None

    # Derived artwork follows the current songs, without writing a stale playlist cover.
    store.playlists.set_playlist_tracks(playlists["new"], [no_art, b, a])
    assert rows()["new"]["thumbnail"] == second
    store.playlists.set_playlist_tracks(playlists["new"], [no_art, blank_art])
    assert rows()["new"]["thumbnail"] is None
    assert store.playlists.get_playlist(playlists["new"]).thumbnail is None


def test_playlists_page_carries_generated_created_at(store):
    # The Generated card is ordered newest-first client-side (genRows in library-playlists.js sorts by `created`),
    # which relies on each playlist's actual created_at flowing into the page rows.
    import json
    import re
    iid = store.accounts.upsert_account("main", None, True)
    store.playlists.upsert_playlist(iid, "PLold", "Older Gen", 1, "h", 0.0, created_at=100.0)
    store.playlists.upsert_playlist(iid, "PLnew", "Newer Gen", 1, "h", 0.0, created_at=200.0)
    for ytm in ("PLold", "PLnew"):
        store.playlists.set_playlist_group(ytm, "Generated")
        store.playlists.mark_generated_playlist(ytm)
    c = _client(store, lambda: {iid: FakeClient()})
    r = c.get("/playlists")
    assert r.status_code == 200
    rows = playlist_rows(r.text)
    created = {row["ytm"]: row["created"] for row in rows}
    assert created["PLold"] == 100.0 and created["PLnew"] == 200.0


def test_generated_sort_recovers_dates_without_claiming_imports_were_created_at_sync(store):
    import json
    import re
    from datetime import datetime

    iid = store.accounts.upsert_account("main", None, True)
    cases = [
        ("known", "Renamed generated mix", 100, 100),
        ("recipe", "Cluster mix", None, 200),
        ("dated", "Fresh songs - October 20 2026 #1", None,
         datetime(2026, 10, 20).timestamp()),
        ("invalid", "Fresh songs - October 32 2026 #1", None, None),
        ("unknown", "Imported mix", None, None),
    ]
    for ytm, title, created, _ in cases:
        store.playlists.upsert_playlist(iid, ytm, title, 0, "h", 500, created_at=created)
        store.playlists.set_playlist_group(ytm, "Generated")
        store.playlists.mark_generated_playlist(ytm)
    store.playlist_recipes.set_recipe("recipe", {}, now=200)
    store.playlist_recipes.set_recipe("known", {}, now=300)  # actual creation date takes precedence

    response = _client(store, lambda: {iid: FakeClient()}).get("/playlists")
    rows = playlist_rows(response.text)
    rows = {r["ytm"]: r for r in rows}
    for ytm, _, created, expected in cases:
        assert rows[ytm]["generated_created"] == expected
        assert rows[ytm]["created"] == created
        assert rows[ytm]["is_new"] is False
    assert store.playlists.get_playlists()[0].first_seen == 500


def test_new_playlists_use_seven_day_creation_window_not_recent_edits(store):
    import json
    import re
    now = 2_000_000
    cutoff = now - 7 * 86400
    iid = store.accounts.upsert_account("main", None, True)
    for ytm, created_at in (("today", now), ("boundary", cutoff), ("old", cutoff - 1),
                            ("edited", cutoff - 1), ("hidden", now), ("LM", now),
                            ("unknown", None), ("future", now + 1), ("generated", now),
                            ("recipe", None), ("303", None), ("Brexit List", None)):
        store.playlists.upsert_playlist(iid, ytm, ytm, 0, "", now, created_at=created_at)
    # Neither sync, a rename nor song edits makes an existing playlist new again.
    edited = store.playlists.upsert_playlist(iid, "edited", "Renamed", 2, "new hash", now)
    store.playlists.set_playlist_title(edited, "Renamed again", now)
    store.playlists.set_playlist_track_count(edited, 3, now)
    store.playlists.hide_playlist("hidden")
    store.playlist_recipes.set_recipe("recipe", {"theme": "updated recipe"}, now)
    store.playlists.set_playlist_group("generated", "Generated")
    store.playlists.mark_generated_playlist('generated')
    c = _client(store, lambda: {iid: FakeClient()}, now=now)
    html = c.get("/playlists").text
    rows = playlist_rows(html)
    assert {row["ytm"] for row in rows if row["is_new"]} == {"today", "boundary"}
    assert "hidden" not in {row["ytm"] for row in rows}
    assert next(row for row in rows if row["ytm"] == "edited")["created"] == cutoff - 1


def test_playlists_page_hides_group_view_and_column_without_groups(store):
    iid = store.accounts.upsert_account("main", None, True)
    store.playlists.upsert_playlist(iid, "PLA", "Alpha", 1, "h", 0.0)
    c = _client(store, lambda: {iid: FakeClient()})

    html = c.get("/playlists").text

    assert "All together" not in html and "By group" not in html
    assert 'class="sorth col-group"' not in html


def test_generated_only_does_not_show_main_table_group_controls(store):
    iid = store.accounts.upsert_account("main", None, True)
    store.playlists.upsert_playlist(iid, "PLG", "Generated playlist", 1, "h", 0.0)
    store.playlists.set_playlist_group("PLG", "Generated")
    store.playlists.mark_generated_playlist('PLG')
    c = _client(store, lambda: {iid: FakeClient()})

    html = c.get("/playlists").text

    assert "All together" not in html and "By group" not in html
    assert 'class="sorth col-group"' not in html
    assert "Click a column heading to sort." not in html
    assert 'class="gen-grp-head"' in html and 'class="playlist-shortcut"' in html
    assert "Generated playlists" in html and "Collapse generated playlists" in html
    assert ">Activity<span" in html and 'class="pl-activity"' in html
    notice = html.split('class="section-note gen-gc-note"', 1)[1].split('</p>', 1)[0]
    assert 'Cleanup removes generated playlists here and on YouTube' in notice
    assert 'use <strong>Promote to library</strong> to keep them.' in notice
    assert 'undo' not in notice.lower() and 'href="/actions"' not in notice


def test_waterfall_registry_includes_all_providers():
    from yt_playlist.providers import waterfall
    # the waterfall harness can dispatch to every provider, each exposing the probe interface
    assert set(waterfall.REGISTRY) == {"musicbrainz", "lastfm", "discogs", "deezer", "acousticbrainz", "wikidata", "itunes"}
    for mod in waterfall.REGISTRY.values():
        assert hasattr(mod, "probe") and hasattr(mod, "available")
