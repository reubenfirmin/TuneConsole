"""Bulk identity transfers validate selections and preserve individual playlist outcomes."""
import json
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient, _track
from tests.home_fixture_support import without_metadata_providers
from tests.store_fixture_support import bounded_consumer_schema, file_consumer_store as store
from yt_playlist.core import fao
from yt_playlist.core.config import AccountConfig
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.usefixtures('transfer_routes', 'without_metadata_providers')


@pytest.fixture(scope='session')
def _pristine_current_schema(_pristine_empty_schema):
    return _pristine_empty_schema


@pytest.fixture
def transfer_routes(monkeypatch):
    from fastapi import APIRouter
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, audio_vibes, move

    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [module.build(ctx)
        for module in (app_update, audio_vibes, move)])
    monkeypatch.setattr(webapp, 'build_bridge_route', lambda ctx: APIRouter())
    monkeypatch.setattr(webapp, '_install_idle_shutdown', lambda *args: None)


@pytest.fixture
def transfers(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    source = store.accounts.upsert_account("Main", None, True)
    target = store.accounts.upsert_account("Alt", None, False)
    playlists = []
    tracks = {}
    for n, title in enumerate(("Evening", "Mix", "Weekend")):
        ytm = f"PL{n}"
        pid = store.playlists.upsert_playlist(source, ytm, title, 1, "h", 1.0)
        tid = store.tracks.upsert_track(f"v{n}", f"Song {n}", "Artist", None, 200, 1)
        store.playlists.set_playlist_tracks(pid, [tid])
        tracks[ytm] = [_track(f"v{n}", f"Song {n}", "Artist")]
        playlists.append(pid)
    other = store.playlists.upsert_playlist(target, "PL_ALT", "Already here", 0, "h", 1.0)
    src_client = FakeClient(tracks=tracks)
    tgt_client = FakeClient(catalog={t[0]["videoId"]: t[0] for t in tracks.values()})
    clients = {source: src_client, target: tgt_client}
    refreshes = []
    bridge = SimpleNamespace(send_control=refreshes.append)
    app = create_app(store, lambda: clients, now_fn=lambda: 1.0, bridge=bridge)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield SimpleNamespace(store=store, source=source, target=target, playlists=playlists,
                              other=other, src_client=src_client, tgt_client=tgt_client,
                              refreshes=refreshes, client=client)


def _transfer(t, ids=None, *, copy=False, **overrides):
    data = {"ids": ",".join(map(str, t.playlists if ids is None else ids)),
            "source_identity": t.source, "target_identity": t.target,
            "copy_only": "1" if copy else ""}
    return t.client.post("/move/bulk", data={**data, **overrides})


def test_bulk_copy_keeps_separate_playlists_and_originals(transfers):
    t = transfers
    response = _transfer(t, [t.playlists[0], t.playlists[2], t.playlists[0]], copy=True)

    assert response.status_code == 200
    assert "Copied 2 playlists." in response.text
    assert [p[1] for p in t.tgt_client.created] == ["Evening", "Weekend"]
    assert all(t.store.playlists.get_playlist(pid) for pid in t.playlists)
    copies = [p for p in t.store.playlists.get_playlists() if p.account_id == t.target and p.id != t.other]
    assert sorted((p.title, p.track_count) for p in copies) == [("Evening", 1), ("Weekend", 1)]
    assert t.src_client.deleted == []
    assert t.refreshes == []


def test_bulk_move_deletes_only_selected_and_backs_up_each(transfers):
    t = transfers
    response = _transfer(t, t.playlists[:2])

    assert "Moved 2 playlists." in response.text
    assert all(t.store.playlists.get_playlist(pid) is None for pid in t.playlists[:2])
    assert t.store.playlists.get_playlist(t.playlists[2]) is not None
    assert t.src_client.deleted == ["PL0", "PL1"]
    assert t.refreshes == [{"type": "refresh-view", "playlist": pid} for pid in ("PL0", "PL1")]
    actions = t.store.actions.get_actions()
    assert len(actions) == 2
    expected = {f'PL{index}': (t.playlists[index], f'v{index}') for index in range(2)}
    backups = set()
    for action in actions:
        playlist = json.loads(action.params_json)['src_ytm']
        local_id, video = expected.pop(playlist)
        backup = json.loads(action.undo_json)["backup"]
        assert Path(backup).is_file()
        saved = json.loads(fao.read(backup).bytes.decode())
        assert saved['playlist_id'] == local_id and saved['ytm_playlist_id'] == playlist
        assert saved['identity_id'] == t.source
        assert [track['video_id'] for track in saved['tracks']] == [video]
        backups.add(backup)
    assert not expected and len(backups) == 2


@pytest.mark.parametrize("invalid", ["99999", "other", "bad", " "])
def test_invalid_selection_is_rejected_before_any_copy(transfers, invalid):
    t = transfers
    ids = str(t.other) if invalid == "other" else invalid
    response = _transfer(t, ids=f"{t.playlists[0]},{ids}".split(",") if invalid != " " else [" "])

    assert response.status_code == 200
    assert response.context["error"]
    assert not response.context["results"]
    assert not t.tgt_client.created
    assert not t.src_client.deleted


def test_removed_target_is_rejected_even_from_a_stale_page(transfers):
    t = transfers
    t.store.accounts.replace_accounts([AccountConfig("Main", None, True, t.source)])
    response = _transfer(t)
    assert "An identity has been removed" in response.text
    assert not t.tgt_client.created


def test_same_identity_is_rejected(transfers):
    t = transfers
    response = _transfer(t, target_identity=t.source)
    assert "Pick two different identities" in response.text
    assert not t.tgt_client.created


def test_one_failure_does_not_hide_or_prevent_other_results(transfers, monkeypatch):
    t = transfers
    create = t.tgt_client.create_playlist

    def fail_mix(title, description):
        if title == "Mix":
            raise ValueError("This playlist could not be created.")
        return create(title, description)

    monkeypatch.setattr(t.tgt_client, "create_playlist", fail_mix)
    response = _transfer(t)

    assert "Moved 2 playlists. 1 failed." in response.text
    assert "Transfer not confirmed. Review Actions before trying again." in response.text
    assert '<details open>' in response.text
    assert t.store.playlists.get_playlist(t.playlists[1]) is not None
    assert t.src_client.deleted == ["PL0", "PL2"]


def test_move_with_no_exact_videos_keeps_source_without_creating_empty_copy(transfers):
    t = transfers
    missing = t.store.tracks.upsert_track(None, "Unfindable song", "Unknown artist", None, 200, 1)
    t.store.playlists.set_playlist_tracks(t.playlists[1], [missing])
    response = _transfer(t, t.playlists[:2])

    assert "Moved 1 playlist. 1 failed." in response.text
    assert "This playlist has no exact YouTube tracks to transfer." in response.text
    assert t.store.playlists.get_playlist(t.playlists[1]) is not None
    assert t.src_client.deleted == ["PL0"]
    assert [created[1] for created in t.tgt_client.created] == ["Evening"]


def test_delete_failure_reports_kept_source_without_losing_copy(transfers, monkeypatch):
    t = transfers

    def refuse_delete(_playlist):
        raise ValueError("YouTube refused")

    monkeypatch.setattr(t.src_client, "delete_playlist", refuse_delete)
    response = _transfer(t, t.playlists[:1])
    assert "Copied 1 playlist." in response.text
    assert "Copy created. Source deletion needs review in Actions." in response.text
    assert "YouTube refused" not in response.text
    assert "Source kept" not in response.text
    assert t.store.playlists.get_playlist(t.playlists[0]) is not None
    assert len(t.tgt_client.created) == 1
    assert not t.refreshes


@pytest.mark.parametrize("failure", ["rejected", "partial_delivery", "unreadable_destination"])
def test_incomplete_delivery_keeps_source_and_explains_why(transfers, monkeypatch, failure):
    from yt_playlist.library import undo_capture

    t = transfers
    add = t.tgt_client.add_playlist_items
    get = t.tgt_client.get_playlist
    waits = []
    reads = []
    monkeypatch.setattr(undo_capture, 'capture_post',
                        partial(undo_capture.capture_post, sleep=waits.append))

    def fail_add(playlist, videos):
        if failure == "rejected":
            return {"status": "STATUS_FAILED"}
        if failure == "partial_delivery":
            return {"status": "STATUS_SUCCEEDED"}
        return add(playlist, videos)

    def read(playlist, limit=None):
        reads.append(playlist)
        if failure == "unreadable_destination":
            return {}  # a malformed response cannot confirm delivery, even after a successful add
        return get(playlist, limit)

    monkeypatch.setattr(t.tgt_client, "add_playlist_items", fail_add)
    monkeypatch.setattr(t.tgt_client, "get_playlist", read)
    response = _transfer(t, t.playlists[:1])

    assert '<details open>' in response.text
    if failure == "rejected":
        assert "Source kept" in response.text
        assert "1 track remains in the local playlist" in response.text
        assert "some tracks could not be added to the target account" in response.text
        assert "0 tracks added to the target account" in response.text
    else:
        assert "Copy created. Source deletion needs review in Actions." in response.text
        assert "Copied 1 track." not in response.text
        assert waits == [0.5, 1.0]
        # Three evidence retries, followed by the independent deletion guard
        # (which itself retries malformed readbacks up to three times).
        assert reads == ['PL_NEW_0'] * (6 if failure == 'unreadable_destination' else 4)
    assert t.store.playlists.get_playlist(t.playlists[0]) is not None
    assert not t.src_client.deleted
    assert not t.refreshes
    assert any(p.provider_playlist_id == "PL_NEW_0" for p in t.store.playlists.get_playlists())
