"""Playlist actions keep their current local state across a page refresh."""
import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from yt_playlist.library.ops import PlaylistOps
from yt_playlist.web.app import create_app


@pytest.fixture
def library(store):
    iid = store.accounts.upsert_account("main", None, True)
    first = store.playlists.upsert_playlist(iid, "PLA", "Alpha", 0, "", 0)
    second = store.playlists.upsert_playlist(iid, "PLB", "Beta", 0, "", 0)
    client = TestClient(create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1),
                        base_url="http://127.0.0.1")
    return client, first, second


def test_delete_batch_queues_each_unique_playlist_without_provider_write(store, library):
    client, first, second = library
    response = client.post("/playlists/delete", data={"ids": f"{first},{second},{first}"})
    assert response.status_code == 200 and response.headers["hx-refresh"] == "true"
    hidden = store.playlists.get_hidden_playlists()
    assert store.playlists.get_playlist(first).playlist_scope_id in hidden
    assert store.playlists.get_playlist(second).playlist_scope_id in hidden
    assert len([action for action in store.actions.get_actions()
                if action.kind == "delete_playlist" and action.status == "delete_pending"]) == 2
    page = client.get("/playlists")
    assert page.status_code == 200
    assert "Alpha" not in page.text and "Beta" not in page.text


def test_delete_batch_keeps_a_failed_local_item_visible_and_queues_the_other(store, library, monkeypatch):
    from yt_playlist.controllers import library_actions
    from yt_playlist.controllers.youtube.playlist_deletion import queue_playlist_delete

    client, first, second = library
    def fail_first(source, pid, now):
        if pid == first:
            raise ValueError("internal-diagnostic-879")
        return queue_playlist_delete(source, pid, now)
    monkeypatch.setattr(library_actions, "queue_playlist_delete", fail_first)
    response = client.post("/playlists/delete", data={"ids": f"{first},{second}"})
    assert response.status_code == 200 and response.headers["hx-refresh"] == "true"
    assert "internal-diagnostic-879" not in response.text
    hidden = store.playlists.get_hidden_playlists()
    assert store.playlists.get_playlist(first).playlist_scope_id not in hidden
    assert store.playlists.get_playlist(second).playlist_scope_id in hidden
    assert len([action for action in store.actions.get_actions()
                if action.kind == "delete_playlist" and action.status == "delete_pending"]) == 1


@pytest.mark.parametrize("skipped", [0, 1])
def test_copy_counts_destination_and_missing_songs_survive_refresh(library, monkeypatch, skipped):
    client, first, _ = library
    monkeypatch.setattr(PlaylistOps, "copy", lambda *args: {"title": "New copy", "new_ytm": "NEW",
        "added": 2, "skipped": skipped, "skipped_video_ids": ["missing-song"] if skipped else []})
    response = client.post("/playlists/copy", data={"ids": str(first), "name": "New copy"})
    assert response.json()["status"] == ("partial" if skipped else "complete")
    page = client.get(response.headers["hx-redirect"])
    assert "Copied 2 track(s) to New copy" in page.text
    assert 'https://music.youtube.com/playlist?list=NEW' in page.text
    if skipped:
        assert "missing-song" in page.text and "Repeating Copy creates another playlist" in page.text


def test_copy_exception_is_a_failure_with_uncertainty_and_recovery_guidance(library, monkeypatch):
    client, first, _ = library
    calls = []
    def fail(*args):
        calls.append(args)
        raise RuntimeError("Connection lost: internal-diagnostic-879")
    monkeypatch.setattr(PlaylistOps, "copy", fail)
    response = client.post("/playlists/copy", data={"ids": str(first), "name": "My retained copy name"})
    assert response.status_code == 422 and response.json()["status"] == "failed"
    assert response.json()["source_ids"] == [first]
    assert response.json()["copy_name"] == "My retained copy name"
    assert "internal-diagnostic-879" not in response.text
    for _ in range(2):
        page = client.get(response.headers["hx-redirect"])
        assert "Alpha" in page.text and "Copy not confirmed" in page.text
        assert "Connection lost" not in page.text
        assert 'role="alert"' not in page.text
        assert "Check YouTube for a newly created playlist before retrying" in page.text
    assert len(calls) == 1


