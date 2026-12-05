import json
import pytest
from tests.enrichment_support import complete_entries
from html.parser import HTMLParser
from fastapi.testclient import TestClient

from yt_playlist.web.app import create_app
from tests.conftest import FakeClient


class _TrackInputParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.value = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and attrs.get("name") == "track":
            self.value = attrs.get("value")


def _seed(store, genre="Techno"):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.tracks.upsert_track("v1", "Anchor", "Band", None, None)
    b = store.tracks.upsert_track("v2", "Bonus", "Band", None, None)
    if genre:
        store.tracks.set_track_genre(a, genre)
        store.tracks.set_track_genre(b, genre)
    target = store.playlists.upsert_playlist(iid, "PT", "Target", 1, "h", 0.0)
    store.playlists.set_playlist_tracks(target, [a])
    other = store.playlists.upsert_playlist(iid, "PO", "Other", 2, "h2", 0.0)
    store.playlists.set_playlist_tracks(other, [a, b])
    app = create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1.0)
    return target, TestClient(app, base_url="http://127.0.0.1")


def test_playlist_suggestions_fragment_renders_fits(store):
    target, c = _seed(store)
    r = c.get(f"/playlist/{target}/suggestions")
    assert r.status_code == 200
    assert "Complete this playlist" in r.text
    assert "Bonus" in r.text                       # a fitting owned track


def test_playlist_completion_explains_when_the_only_suggestion_is_another_version(store):
    target, client = _seed(store)
    store.tracks.edit_recording_relationships('v2', 'link', kind='cover_of', other_video='v1', now=1)
    response = client.get(f'/playlist/{target}/suggestions')
    assert 'Additional versions of the same songs were left out.' in response.text
    assert 'Bonus' not in response.text


def test_playlist_completion_only_offers_playable_related_videos(store):
    target, client = _seed(store)
    artist = "Related Artist"
    store.artist_similarity.cache_similar(store.artists.key("Band"), [[artist, .9]], now=1)
    for video, title, genre, available in (
        ("playable", "Playable candidate", "Techno", True),
        ("unavailable", "Unavailable candidate", "Techno", False),
        ("wrong-genre", "Wrong genre candidate", "Jazz", True),
    ):
        store.tracks.upsert_track(video, title, artist, available=available, library=False)
        store.discovery.upsert_discovered_track(f"{title.lower()}|related artist", video, title,
                                                artist, "", None, genre, None, None, 1)
        store.tracks.set_track_genre(store.tracks.track_ids_for_videos([video])[video], genre)

    fragment = client.get(f"/playlist/{target}/suggestions")
    assert fragment.status_code == 200
    assert '"video_id": "playable"' in fragment.text
    assert "Unavailable candidate" not in fragment.text
    assert "Wrong genre candidate" not in fragment.text

    preferred = store.discovery.discovered_tracks_by_keys(["unavailable candidate|related artist"])
    recording_id = preferred["unavailable candidate|related artist"]["recording_id"]
    store.tracks.upsert_track("alternate", "Unavailable candidate (alternate video)", artist,
                              available=True, library=False)
    store.tracks.associate_youtube_item("alternate", recording_id, source="verified",
                                       evidence={"isrc": "same recording"}, now=1., same_recording=True)
    fragment = client.get(f"/playlist/{target}/suggestions")
    assert fragment.status_code == 200
    assert "watch?v=alternate" in fragment.text
    assert '"videoId": "alternate"' in fragment.text
    assert '"videoId": "unavailable"' not in fragment.text
    assert "watch?v=unavailable" not in fragment.text
    assert "Wrong genre candidate" not in fragment.text


def test_playlist_suggestions_unknown_id_404(store):
    _, c = _seed(store)
    assert c.get("/playlist/999999/suggestions").status_code == 404


def test_playlist_page_lazy_loads_suggestions(store):
    target, c = _seed(store)
    assert f"/playlist/{target}/suggestions" in c.get(f"/playlist/{target}").text


def test_suggestion_card_has_wired_add_button(store):
    target, c = _seed(store)
    frag = c.get(f"/playlist/{target}/suggestions").text
    assert f"/playlist/{target}/add-tracks" in frag    # Add posts to the existing endpoint
    assert 'name="track"' in frag and "+ Add" in frag and "v2" in frag
    parser = _TrackInputParser()
    parser.feed(frag)
    assert json.loads(parser.value)["videoId"] == "v2"  # browser receives the complete JSON value


def test_recs_rebuild_endpoint(store):
    store.accounts.upsert_account("main", None, True)
    app = create_app(store, lambda: {}, now_fn=lambda: 1.0)
    c = TestClient(app, base_url="http://127.0.0.1")
    r = c.post("/recs/rebuild")
    assert r.status_code == 200 and r.json()["ok"] is True


def test_add_suggested_track_adds_it_to_the_playlist(store):
    target, c = _seed(store)
    # what the Add button POSTs for the "Bonus" suggestion (videoId v2): a 'track' form field
    r = c.post(f"/playlist/{target}/add-tracks",
               data={"track": json.dumps({"videoId": "v2", "title": "Bonus", "artist": "Band"})})
    assert r.status_code == 200
    assert "bonus|band" in store.playlists.get_playlist_track_keys(target)


def test_suggestion_add_appends_row_without_refresh(store):
    target, c = _seed(store)
    track = json.dumps({"videoId": "v2", "title": "Bonus", "artist": "Band"})
    r = c.post(f"/playlist/{target}/add-tracks", data={"track": track, "suggestion": "1"})
    assert r.status_code == 200
    assert "HX-Refresh" not in r.headers
    assert 'class="suggestion-add-result"' in r.text
    assert 'class="suggestion-track-row"' in r.text
    assert 'data-vid="v2"' in r.text
    assert 'data-track-count="2"' in r.text


@pytest.mark.parametrize('change', ['destination', 'memberships'])
def test_suggestion_add_rechecks_current_destination_and_versions(store, change):
    target, client = _seed(store)
    store.tracks.upsert_track('v3', 'Bonus (Extended Mix)', 'Band', duration_s=240)
    if change == 'destination':
        store.tracks.edit_recording_relationships('v3', 'link', kind='remix_of', other_video='v2', now=1)
    parser = _TrackInputParser()
    parser.feed(client.get(f'/playlist/{target}/suggestions').text)
    assert json.loads(parser.value)['videoId'] == 'v2'

    manual = client.post(f'/playlist/{target}/add-tracks', data={'track': json.dumps({
        'videoId': 'v3', 'title': 'Bonus (Extended Mix)', 'artist': 'Band', 'duration': 240,
    })})
    assert manual.status_code == 200
    if change == 'memberships':
        store.tracks.edit_recording_relationships('v3', 'link', kind='remix_of', other_video='v2', now=2)
    before = store.playlists.device_playlist(target)
    assert [entry['primary_video_id'] for entry in before['entries']] == ['v1', 'v3']

    refused = client.post(f'/playlist/{target}/add-tracks', data={
        'track': parser.value, 'suggestion': '1', 'allow_version_conflict': '1',
    })
    assert store.playlists.device_playlist(target) == before
    assert refused.headers.get('X-Playlist-Version-Conflict') == '1'
    assert 'suggestion-add-result' not in refused.text
    assert 'Add anyway' not in refused.text

    # A deliberate manual addition can still retain both versions.
    added = client.post(f'/playlist/{target}/add-tracks', data={'track': parser.value})
    assert added.status_code == 200
    assert [entry['primary_video_id'] for entry in
            store.playlists.device_playlist(target)['entries']] == ['v1', 'v3', 'v2']


def test_genreless_suggestion_add_requeues_enrichment(store):
    target, c = _seed(store, genre=None)
    tid = store.tracks.track_ids_for_videos(["v2"])["v2"]
    complete_entries(store, [tid], now=5.0)  # an earlier provider miss would otherwise wait 30 days
    store.enrichment_state._configure_providers({'musicbrainz': {'fingerprint': 'test', 'status': 'available'}})

    class Worker:
        triggered = 0

        def trigger(self):
            self.triggered += 1

    worker = Worker()
    c.app.state.ctx.enrich_worker = worker
    track = json.dumps({"videoId": "v2", "title": "Bonus", "artist": "Band"})
    r = c.post(f"/playlist/{target}/add-tracks", data={"track": track, "suggestion": "1"})

    assert r.status_code == 200 and worker.triggered == 1
    row = store.tracks.track_detail('v2')
    assert row["first_enriched_at"] == row["last_enriched_at"] == 5.0
    assert store.enrichment_state.enrichment_provider_jobs(row['recording_id']) == ['musicbrainz']


def test_suggestion_dismiss_is_reasoned(store):
    target, c = _seed(store)
    frag = c.get(f"/playlist/{target}/suggestions").text
    # The shared song menu gets the suggestion's identity and playlist scope for reasoned feedback.
    assert '"suggestion": true' in frag and '"key": "bonus|band"' in frag
    assert f'"pid": {target}' in frag
    assert 'song-menu-trigger' in frag
