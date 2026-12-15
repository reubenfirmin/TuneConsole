"""Merge editor selections, ordering and execution routes."""
from urllib.parse import parse_qs, urlsplit

import pytest
from tests.conftest import FakeClient, _track
from tests.web_support import _client, complete_merge_update
from tests.web_consumer_support import install_routes, route_schema, route_store


@pytest.mark.parametrize("return_to, label", [
    ("/cleanup", "Back to cleanup"),
    ("/cleanup#overlaps", "Back to cleanup"),
    ("/playlists?sort=name#list", "Back to playlists"),
])
def test_merge_apply_route(route_store, monkeypatch, tmp_path, return_to, label):
    store = route_store
    install_routes(monkeypatch, 'merge', 'actions')
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PLA", "A", 1, "h", 1.0)
    b = store.playlists.upsert_playlist(iid, "PLB", "B", 1, "h", 1.0)
    t1 = store.tracks.upsert_track("v1", "One", "X", None, None, 1)
    t2 = store.tracks.upsert_track("v2", "Two", "X", None, None, 1)
    store.playlists.set_playlist_tracks(a, [t1]); store.playlists.set_playlist_tracks(b, [t2])
    client = FakeClient(tracks={"PLA": [_track("v1", "One", "X")],
                                "PLB": [_track("v2", "Two", "X")]})
    c = _client(store, lambda: {iid: client})
    page = c.get("/merge", params={"ids": f"{a},{b}", "return": return_to})
    assert label in page.text and 'class="ui-arrow ui-arrow--left"' in page.text
    assert f'href="{return_to}"' in page.text
    r = c.post(f"/merge/apply?ids={a},{b}")
    assert r.status_code == 200
    destination = urlsplit(r.headers["hx-redirect"])
    expected = urlsplit(return_to)
    assert destination.path == expected.path
    assert destination.fragment == expected.fragment
    query = parse_qs(destination.query)
    assert "Merged into" in query["flash"][0]
    assert query["flash_pl"] == ["PLA"]
    if expected.query:
        assert query["sort"] == ["name"]
    assert store.playlists.get_playlist(b) is None
    assert client.deleted == []
    from yt_playlist.controllers.youtube.playlist_deletion import queued_playlist_deletions, run_playlist_delete
    pending = queued_playlist_deletions(store)
    assert len(pending) == 1
    run_playlist_delete(store, pending[0], {iid: client}, 2.0)
    assert client.deleted == ["PLB"]
    log = c.get("/actions").text
    assert "merged into “A”, deleted “B”" in log
    assert "merge_draft" not in log
    assert "/undo/" in log


def test_merge_apply_ignores_stale_ids_in_url(store, monkeypatch, tmp_path):
    # a non-existent id in ?ids (e.g. a playlist deleted after the link was made) must not break Apply:
    # the editor renders the existing playlists, and Apply operates on that filtered member set.
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PLA", "A", 1, "h", 1.0)
    b = store.playlists.upsert_playlist(iid, "PLB", "B", 1, "h", 1.0)
    t1 = store.tracks.upsert_track("v1", "One", "X", None, None, 1)
    store.playlists.set_playlist_tracks(a, [t1]); store.playlists.set_playlist_tracks(b, [t1])
    client = FakeClient(tracks={pid: [_track("v1", "One", "X")] for pid in ("PLA", "PLB")})
    c = _client(store, lambda: {iid: client})
    c.get(f"/merge?ids={a},{b},99999")                    # 99999 doesn't exist
    r = c.post(f"/merge/apply?ids={a},{b},99999")
    assert r.status_code == 200 and r.headers.get("hx-redirect")   # applied (not the 422 error toast)
    assert store.playlists.get_playlist(b) is None                  # kept A, deleted B -> merge ran

def test_merge_editor_renders_nway(store):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PLA", "Mix", 2, "h", 1.0)
    b = store.playlists.upsert_playlist(iid, "PLB", "Mix", 2, "h", 1.0)
    t1 = store.tracks.upsert_track("v1", "One", "X", None, 1); t2 = store.tracks.upsert_track("v2", "Two", "X", None, 1)
    store.playlists.set_playlist_tracks(a, [t1, t2]); store.playlists.set_playlist_tracks(b, [t1])
    c = _client(store, lambda: {iid: FakeClient()})
    body = c.get(f"/merge?ids={a},{b}").text
    assert "Where should the result go" in body and "One" in body and "Two" in body


def test_merge_update_toggle_and_setall_persist(store):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PLA", "Mix", 2, "h", 1.0)
    b = store.playlists.upsert_playlist(iid, "PLB", "Mix2", 2, "h", 1.0)
    t1 = store.tracks.upsert_track("v1", "One", "X", None, None, 1)
    t2 = store.tracks.upsert_track("v2", "Two", "X", None, None, 1)
    store.playlists.set_playlist_tracks(a, [t1, t2]); store.playlists.set_playlist_tracks(b, [t1])
    c = _client(store, lambda: {iid: FakeClient()})
    c.get(f"/merge?ids={a},{b}")                          # all included -> count 2 / 2
    upd = f"/merge/update?ids={a},{b}"
    r = complete_merge_update(c, upd, data={"field": "toggle", "value": "v:v1"})
    assert r.status_code == 200 and "1 / 2" in r.text     # one excluded now
    log = c.get("/actions").text
    assert "merge_draft" not in log and "No actions yet." in log
    assert store.actions.get_draft(f"{a},{b}") is not None
    # the draft survives a "refresh" (re-GET), v1 still excluded
    assert "1 / 2" in c.get(f"/merge?ids={a},{b}").text
    assert "0 / 2" in complete_merge_update(c, upd, data={"field": "setall", "value": "0"}).text
    assert "2 / 2" in complete_merge_update(c, upd, data={"field": "setall", "value": "1"}).text


def test_merge_update_sort_mode_keep_pick(store):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PLA", "Mix", 2, "h", 1.0)
    b = store.playlists.upsert_playlist(iid, "PLB", "Mix2", 1, "h", 1.0)
    t1 = store.tracks.upsert_track("v1", "Beta", "X", None, None, 1)
    t2 = store.tracks.upsert_track("v2", "Alpha", "X", None, None, 1)
    store.playlists.set_playlist_tracks(a, [t1, t2]); store.playlists.set_playlist_tracks(b, [t1])
    c = _client(store, lambda: {iid: FakeClient()})
    c.get(f"/merge?ids={a},{b}")
    upd = f"/merge/update?ids={a},{b}"
    alpha = complete_merge_update(c, upd, data={"field": "sort", "value": "alpha"}).text
    assert alpha.index("Alpha") < alpha.index("Beta")       # alpha sort orders by title
    # mode / keep / pick / an unknown field all dispatch and re-render without error
    for field, value in (("mode", "ducks"), ("keep", "all"), ("pick", "v:v1:1"), ("bogus", "x")):
        assert complete_merge_update(c, upd, data={"field": field, "value": value}).status_code == 200
    assert 'value="all" checked' in c.get(f"/merge?ids={a},{b}").text   # keep choice survived the refresh


def test_merge_apply_repeat_and_gone_playlists_redirect_without_unavailable_error(store, monkeypatch, tmp_path):
    from yt_playlist.core import action_errors

    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    assert "merge_unavailable" not in action_errors.MESSAGES
    assert all("Choose at least two existing playlists to merge." not in msg
               for msg in action_errors.MESSAGES.values())
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PLA", "Black Acid", 1, "h", 1.0)
    b = store.playlists.upsert_playlist(iid, "PLB", "Black Acid", 1, "h", 1.0)
    t1 = store.tracks.upsert_track("v1", "One", "X", None, None, 1)
    t2 = store.tracks.upsert_track("v2", "Two", "X", None, None, 1)
    store.playlists.set_playlist_tracks(a, [t1])
    store.playlists.set_playlist_tracks(b, [t2])
    client = FakeClient(tracks={"PLA": [_track("v1", "One", "X")], "PLB": [_track("v2", "Two", "X")]})
    c = _client(store, lambda: {iid: client})

    assert c.get(f"/merge?ids={a},{b}&return=/cleanup%23near").status_code == 200
    first = c.post(f"/merge/apply?ids={a},{b}")
    assert first.status_code == 200
    assert urlsplit(first.headers["hx-redirect"]).path == "/cleanup"
    assert store.playlists.get_playlist(b) is None

    # A duplicate/replayed Apply after the first already deleted B redirects cleanly instead of 422.
    repeat = c.post(f"/merge/apply?ids={a},{b}")
    assert repeat.status_code == 200
    assert "Choose at least two" not in repeat.text
    assert urlsplit(repeat.headers["hx-redirect"]).path == "/cleanup"
    assert "Merged into" in parse_qs(urlsplit(repeat.headers["hx-redirect"]).query)["flash"][0]

    # Revisiting the old /merge URL redirects cleanly back to return_to instead of failing.
    revisit = c.get(f"/merge?ids={a},{b}&return=/cleanup%23near", follow_redirects=False)
    assert revisit.status_code == 303 and revisit.headers["location"] == "/cleanup#near"

    # Applying for playlists that never had a merge redirects cleanly without an error message.
    stale = c.post("/merge/apply?ids=99998,99999")
    assert stale.status_code == 200 and stale.headers["hx-redirect"] == "/cleanup"
    assert "Choose at least two" not in stale.text


def test_merge_editor_collapses_same_recording_uploads_and_normalizes_legacy_draft(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PLA", "Alpha", 2, "h", 1.0)
    b = store.playlists.upsert_playlist(iid, "PLB", "Beta", 2, "h", 1.0)
    t1 = store.tracks.upsert_track("v1", "Shared Song", "Artist", None, 200, 1)
    t2 = store.tracks.upsert_track("v2", "Shared Song", "Artist", None, 200, 1)
    t3 = store.tracks.upsert_track("v3", "Unique B", "Artist", None, 180, 1)
    rec1 = store.tracks.catalog_subject(t1)["recording_id"]
    key1 = store.tracks.catalog_subject(t1)["identity_key"]
    store.tracks.associate_youtube_item("v2", rec1, source="test", evidence={"basis": "test"}, now=1.0, same_recording=True)
    store.playlists.set_playlist_tracks(a, [t1])
    store.playlists.set_playlist_tracks(b, [t3, t2])
    # Pre-seed an in-flight legacy draft referencing v:v1 in excluded and v:v2 in pick.
    import json as _json
    store.actions.record_action(
        "merge_draft",
        _json.dumps(dict(excluded=["v:v1"], pick={"v:v2": 1}, sort="playlist", mode="interleaved", keep=str(a), return_to="/cleanup")),
        f"{a},{b}", "draft", None, 1.0,
    )
    client = FakeClient(tracks={"PLA": [_track("v1", "Shared Song", "Artist")],
                                "PLB": [_track("v2", "Shared Song", "Artist"), _track("v3", "Unique B", "Artist")]})
    c = _client(store, lambda: {iid: client})

    body = c.get(f"/merge?ids={a},{b}").text
    # Shared Song appears ONCE (2 total rows, not 3), and legacy v:v1 exclusion renders as 1 / 2.
    assert body.count("Shared Song") == 1
    assert "1 / 2" in body
    # Re-including canonical song works and Apply keeps only one copy of Shared Song + Unique B.
    upd = complete_merge_update(c, f"/merge/update?ids={a},{b}", data={"field": "toggle", "value": f"k:{key1}"})
    assert "2 / 2" in upd.text
    assert _json.loads(store.actions.get_draft(f"{a},{b}").params_json)["pick"] == {f"k:{key1}": 1}
    r = c.post(f"/merge/apply?ids={a},{b}")
    assert r.status_code == 200 and r.headers.get("hx-redirect")
    kept_entries = store.playlists.device_playlist(a)["entries"]
    assert [e["primary_video_id"] for e in kept_entries] == ["v3", "v1"]
    assert kept_entries[1]["track_source_id"] == t1



