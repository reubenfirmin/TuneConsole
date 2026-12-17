"""Clusters tab routes: the page shell, library autosuggest, and a node's push-away expansion ring."""
import json
import math

import numpy as np
import pytest
from fastapi.testclient import TestClient

from yt_playlist.util.matching import identity_key
from yt_playlist.web.app import create_app
from tests.conftest import FakeClient, _track
from tests.web_support import account_client


def _client(store):
    return account_client(store)[:2]


def _unit(deg):
    r = math.radians(deg)
    return (math.cos(r), math.sin(r))


def _modelled_track(store, vid, title, artist, xy):
    store.tracks.upsert_track(vid, title, artist, None, None, thumbnail="t.jpg")
    k = identity_key(title, artist)
    v = np.asarray(xy, dtype=np.float32)
    v /= np.linalg.norm(v) + 1e-9
    return k, (k, v.tobytes())


def test_page_renders_canvas(store):
    c, _ = _client(store)
    _, row = _modelled_track(store, 'canvas', 'A', 'B', np.ones(4))
    store.rec_model.replace_rec_vectors([row])   # model built over a real recording
    html = c.get("/clusters").text
    assert "cluster-canvas" in html          # the pan/zoom canvas mount point
    assert 'Allow multiple versions' not in html


def test_page_without_model_prompts_to_sync(store):
    c, _ = _client(store)
    html = c.get("/clusters").text
    assert "cluster-canvas" not in html      # no model yet -> canvas hidden
    assert "taste model" in html.lower()


def test_search_returns_json_seeds(store):
    c, _ = _client(store)
    _, row = _modelled_track(store, "r1", "Spektrum", "Ritmo", _unit(0))
    store.rec_model.replace_rec_vectors([row])
    res = c.get("/clusters/search", params={"q": "rit"}).json()
    assert any(r["kind"] == "artist" and r["label"] == "Ritmo" for r in res)


def test_expand_returns_pushed_ring(store):
    c, _ = _client(store)
    kp, rp = _modelled_track(store, "p", "Seed", "P", _unit(0))
    ka, ra = _modelled_track(store, "a", "Near A", "A", _unit(20))
    kb, rb = _modelled_track(store, "b", "Near B", "B", _unit(-20))
    kn, rn = _modelled_track(store, "n", "Pruned", "N", _unit(18))   # sits on top of A
    store.rec_model.replace_rec_vectors([rp, ra, rb, rn])

    ring = c.post("/clusters/expand",
                  json={"pos_keys": [kp], "neg_keys": [kn], "exclude": [], "k": 2}).json()["ring"]
    keys = [t["key"] for t in ring]
    assert kp not in keys and kn not in keys          # seeds suppressed
    assert keys[0] == kb                              # push-away demotes A (near the pruned seed)
    assert ring[0]["title"] == "Near B"              # ring carries display metadata


def test_expand_empty_without_model(store):
    c, _ = _client(store)
    ring = c.post("/clusters/expand", json={"pos_keys": ["x|y"], "neg_keys": []}).json()["ring"]
    assert ring == []


def seed_cluster_discoveries(store):
    seed, seed_vector = _modelled_track(store, 'seed', 'Seed', 'Seed Artist', _unit(0))
    discoveries = [('first|artist', 'first-video', 'First', _unit(0)),
                   ('second|artist', 'second-video', 'Second', _unit(20))]
    for key, video, title, _ in discoveries:
        store.discovery.upsert_discovered_track(key, video, title, 'Artist', None, None, 'Metal', None, None, 1.)
    store.rec_model.replace_rec_vectors([seed_vector])
    assert store.rec_model.publish_content_generation(
        [seed_vector], [(key, np.array(vector, dtype=np.float32).tobytes()) for key, _, _, vector in discoveries],
        json.dumps({'cat': {'genre:metal': 0, 'genre:ambient': 1}, 'ncat': 2, 'cont': []}),
        'test', 'discovery-availability', '')
    return seed


def mark_cluster_video_unavailable(store, use_alternate=False):
    first = store.tracks.track_detail('first-video')
    if use_alternate:
        repository = store.tracks.repository
        with repository.catalog_transaction():
            repository.create_entry(first['recording_id'], first['identity_key'], 'alternate-video', None,
                                    first['title'], first['artist'])
        store.tracks.observe_track_entry('alternate-video', first['title'], first['artist'], available=True, now=2)
    store.tracks.observe_track_entry('first-video', first['title'], first['artist'], available=False, now=2)


def test_expand_uses_current_discovery_availability_with_the_same_content_generation(store):
    client, _ = _client(store)
    seed = seed_cluster_discoveries(store)
    generation = store.rec_model.content_generation()['generation']

    def recordings():
        response = client.post('/clusters/expand', json={'pos_keys': [seed], 'include_new': True, 'k': 2})
        assert response.status_code == 200
        return [row['recording_id'] for row in response.json()['ring']]

    first, second = [store.tracks.track_detail(video)['recording_id'] for video in ('first-video', 'second-video')]
    assert recordings() == [first, second]
    mark_cluster_video_unavailable(store)
    assert store.rec_model.content_generation()['generation'] == generation
    assert recordings() == [second]


def _save_client(store, *, catalog=None):
    iid = store.accounts.upsert_account("main", None, True)
    fc = FakeClient(catalog=catalog)
    app = create_app(store, lambda: {iid: fc}, now_fn=lambda: 1.0)
    return TestClient(app, base_url="http://127.0.0.1"), fc


def _saved_playlist(store, provider):
    # Storage never chooses a different save destination or writes a remote list.
    assert not provider.created and not provider.added
    playlist, = store.playlists.get_playlists()
    entries = store.playlists.device_playlist(playlist.id)['entries']
    return playlist, [entry['primary_video_id'] for entry in entries]


@pytest.mark.parametrize('use_alternate', [False, True], ids=['omit', 'alternate'])
def test_save_resolves_current_videos_for_the_original_recordings(store, use_alternate):
    seed = seed_cluster_discoveries(store)
    videos = ['first-video', 'second-video', 'alternate-video']
    client, provider = _save_client(store, catalog={
        video: _track(video, video, 'Artist', set_video_id=f'set-{video}') for video in videos
    })
    expansion = client.post('/clusters/expand', json={'pos_keys': [seed], 'include_new': True, 'k': 2})
    assert expansion.status_code == 200
    ring = expansion.json()['ring']
    assert [row['recording_id'] for row in ring] == [store.tracks.track_detail(v)['recording_id'] for v in videos[:2]]
    assert all('video_id' not in row and 'local_id' not in row for row in ring)
    keys = [row['key'] for row in ring]
    mark_cluster_video_unavailable(store, use_alternate)

    result = client.post('/clusters/save', data={
        'name': 'Retained cluster', 'keep_keys': json.dumps(keys), 'journey': 'shuffle',
    })
    assert result.status_code == 200
    assert result.headers['HX-Trigger'] == 'cluster-saved'
    expected = ['alternate-video', 'second-video'] if use_alternate else ['second-video']
    playlist, saved = _saved_playlist(store, provider)
    assert sorted(saved) == expected
    assert store.playlist_recipes.get_recipe(playlist.playlist_scope_id)['journey'] == 'shuffle'


def test_save_resolves_keys_to_tracks(store, caplog):
    c, fc = _save_client(store, catalog={
        'va': _track('va', 'Ta', 'Art', set_video_id='set-va'),
        'vb': _track('vb', 'Tb', 'Art', set_video_id='set-vb')})
    store.tracks.upsert_track("va", "Ta", "Art", None, None)
    store.tracks.upsert_track("vb", "Tb", "Art", None, None)
    keep = [identity_key("Ta", "Art"), identity_key("Tb", "Art")]
    r = c.post("/clusters/save", data={"name": "My Cluster", "keep_keys": json.dumps(keep),
                                       "central_keys": "[]"})
    assert r.status_code == 200
    playlist, videos = _saved_playlist(store, fc)
    assert f'data-generated-playlist="{playlist.id}"' in r.text
    assert f'window.location.assign("/playlist/{playlist.id}")' in r.text
    assert r.headers['HX-Trigger'] == 'cluster-saved'
    # a cluster now saves with its own 'cluster' recipe (#15), so the title is versioned like any
    # generated mix ("My Cluster #1") and its recipe is persisted.
    assert playlist.title == "My Cluster #1"
    assert sorted(videos) == ["va", "vb"]
    assert playlist.track_count == 2
    assert [(track[0], track[1]) for track in store.playlists.get_playlist_tracks_with_meta(
        playlist.id)] == [(identity_key('Ta' if video == 'va' else 'Tb', 'Art'), video)
                         for video in videos]
    assert store.playlist_recipes.get_recipe(playlist.playlist_scope_id)["model"] == "cluster"
    assert 'verify_written_sequence' not in caplog.text


def test_save_always_folds_in_central_tracks(store):
    c, fc = _save_client(store, catalog={
        'va': _track('va', 'Ta', 'Art', set_video_id='set-va'),
        'vc': _track('vc', 'Tc', 'Central', set_video_id='set-vc')})
    store.tracks.upsert_track("va", "Ta", "Art", None, None)
    store.tracks.upsert_track("vc", "Tc", "Central", None, None)
    keep = json.dumps([identity_key("Ta", "Art")])
    central = json.dumps([identity_key("Tc", "Central")])

    # The "Include central tracks" toggle is gone: central seed tracks are always folded into the save.
    c.post("/clusters/save", data={"name": "With Central", "keep_keys": keep, "central_keys": central})
    _, videos = _saved_playlist(store, fc)
    assert "vc" in videos


@pytest.mark.parametrize('journey, order', [
    ('time_machine', ['old', 'new']), ('throwback', ['new', 'old']),
])
def test_save_applies_era_direction_to_two_discoveries(store, journey, order):
    catalog = {video: _track(video, video, 'Artist', set_video_id=f'set-{video}') for video in order}
    client, provider = _save_client(store, catalog=catalog)
    keys = {video: store.discovery.upsert_discovered_track(
        f'{video}|artist', video, video, 'Artist', None, None, 'Techno', year, None, 1.)
        for video, year in [('old', '1982'), ('new', '2022')]}
    response = client.post('/clusters/save', data={
        'name': 'Two eras', 'keep_keys': json.dumps([keys[video] for video in reversed(order)]),
        'central_keys': '[]', 'journey': journey,
    })
    assert response.headers['HX-Trigger'] == 'cluster-saved'
    playlist, written = _saved_playlist(store, provider)
    assert written == order
    assert store.playlist_recipes.get_recipe(playlist.playlist_scope_id)['journey'] == journey


def test_save_spaces_canonical_credits_on_discoveries(store):
    solo = {'name': 'Solo', 'id': 'solo-id'}
    songs = [('solo', 'Solo', [solo]), ('duet', 'Solo & Partner', [solo, {'name': 'Partner', 'id': 'partner-id'}]),
             ('separator', 'Other', [{'name': 'Other', 'id': 'other-id'}])]
    catalog = {video: _track(video, video, artist, set_video_id=f'set-{video}') for video, artist, _ in songs}
    client, provider = _save_client(store, catalog=catalog)
    keys = {video: store.discovery.upsert_discovered_track(
        identity_key(video, artist), video, video, artist, None, None, 'Techno', None, None, 1., credits=credits)
        for video, artist, credits in songs}
    response = client.post('/clusters/save', data={
        'name': 'Shared artist', 'keep_keys': json.dumps(list(keys.values())),
        'central_keys': '[]', 'journey': 'shuffle',
    })
    assert response.headers['HX-Trigger'] == 'cluster-saved'
    _, written = _saved_playlist(store, provider)
    assert set(written) == set(keys)
    assert written[1] == 'separator'


def test_save_rejects_empty(store):
    c, _ = _save_client(store)
    r = c.post("/clusters/save", data={"name": "x", "keep_keys": "[]", "central_keys": "[]"})
    assert r.status_code == 200 and "Couldn't save" in r.text
    assert 'genComplete' not in r.text


def test_save_persists_canvas_for_reopen(store, caplog):
    """A saved playlist retains its full canvas for reopening and regrowing."""
    c, fc = _save_client(store, catalog={
        'va': _track('va', 'Ta', 'Art', set_video_id='set-va')})
    store.tracks.upsert_track("va", "Ta", "Art", None, None)
    keep = json.dumps([identity_key("Ta", "Art")])
    state = json.dumps({"v": 1, "rootId": 1, "nodes": [{"id": 1, "kind": "central"}], "trunk": []})
    r = c.post("/clusters/save", data={"name": "Reopenable", "keep_keys": keep,
                                       "central_keys": "[]", "state": state})
    assert r.status_code == 200
    playlist, videos = _saved_playlist(store, fc)
    assert f'data-generated-playlist="{playlist.id}"' in r.text
    assert f'window.location.assign("/playlist/{playlist.id}")' in r.text
    assert r.headers['HX-Trigger'] == 'cluster-saved'
    assert playlist.title == 'Reopenable #1'
    assert videos == ['va']
    assert playlist.track_count == 1
    assert [(track[0], track[1]) for track in store.playlists.get_playlist_tracks_with_meta(
        playlist.id)] == [(identity_key('Ta', 'Art'), 'va')]
    assert store.playlist_recipes.get_recipe(playlist.playlist_scope_id)['model'] == 'cluster'
    assert 'verify_written_sequence' not in caplog.text
    got = c.get(f"/clusters/state/{playlist.playlist_scope_id}")
    assert got.status_code == 200 and got.json() == json.loads(state)


def test_state_404_when_no_canvas(store):
    c, _ = _save_client(store)
    assert c.get("/clusters/state/UNKNOWN").status_code == 404


def test_save_without_state_stores_no_canvas(store):
    """Older clients (or a save with no state field) don't create a canvas row, so reopen 404s."""
    c, fc = _save_client(store, catalog={
        'va': _track('va', 'Ta', 'Art', set_video_id='set-va')})
    store.tracks.upsert_track("va", "Ta", "Art", None, None)
    keep = json.dumps([identity_key("Ta", "Art")])
    c.post("/clusters/save", data={"name": "NoCanvas", "keep_keys": keep, "central_keys": "[]"})
    playlist, _ = _saved_playlist(store, fc)
    assert c.get(f"/clusters/state/{playlist.playlist_scope_id}").status_code == 404
