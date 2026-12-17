"""Album previews must bind a destination and release before library writes."""
import json

import pytest

from tests.conftest import FakeClient, _track
from tests.test_spotify_library_import import _zip
from yt_playlist.library.spotify_library import (
    import_spotify_library, load_spotify_library, prepare_spotify_library)


@pytest.fixture(autouse=True)
def no_external_release_relationships(monkeypatch):
    """These controlled Spotify IDs have no real provider relationships."""
    monkeypatch.setattr('yt_playlist.providers.musicbrainz.linked_releases', lambda url: [])


class AlbumClient(FakeClient):
    def __init__(self):
        albums = {f"MPRE-{name}": {
            "title": name, "artists": [{"name": "Artist"}], "year": "2001",
            "audioPlaylistId": f"OLAK-{name}", "trackCount": 1,
            "tracks": [_track(f"yt-{name}", f"{name} song", "Artist", album=name)],
        } for name in ("One", "Two", "Three")}
        super().__init__(albums=albums, catalog={
            track["videoId"]: track for album in albums.values() for track in album["tracks"]})
        self.results = {f"{album['title']} Artist": [{
            "browseId": browse, "title": album["title"], "artists": album["artists"], "year": album["year"],
        }] for browse, album in albums.items()}
        self.searches, self.album_ratings = [], []
        self.failed_searches, self.failed_saves = set(), set()

    def search(self, query, filter="songs", **options):
        self.searches.append(query)
        if query in self.failed_searches:
            raise RuntimeError("lookup failed")
        return self.results.get(query, []) if filter == "albums" else []

    def rate_playlist(self, playlist_id, rating):
        if playlist_id in self.failed_saves:
            return {"status": "STATUS_FAILED"}
        self.album_ratings.append((playlist_id, rating))
        return {"status": "STATUS_SUCCEEDED"}


def album_zip(*titles):
    return _zip({"YourLibrary.json": {"albums": [
        {"album": title, "artist": "Artist", "uri": f"spotify:album:{title}"} for title in titles]}})


def test_already_liked_album_finishes_local_save_without_another_rating(store):
    iid = store.accounts.upsert_account("Main", None, True)
    client = AlbumClient()
    client._albums['MPRE-One']['likeStatus'] = 'LIKE'
    report = import_spotify_library(store, album_zip('One'), client, iid, 100)
    assert report['albums_imported'] == 1
    assert client.album_ratings == []
    assert len(store.collection.get_saved_albums()) == 1


def test_saved_multi_artist_album_skips_lookup_on_its_account(store):
    account = store.accounts.upsert_account('Main', None, True)
    other = store.accounts.upsert_account('Other', 'brand', False)
    title = 'In Search Of Sunrise 15'
    for browse in ('MPRE-short', 'MPRE-long'):
        store.collection.add_saved_album({
            'browse': browse, 'title': title, 'artist': 'Markus Schulz, Jerome Isma-Ae, Orkidea',
        }, account_id=account)
    raw = _zip({'YourLibrary.json': {'albums': [
        {'album': title, 'artist': 'Markus Schulz', 'uri': 'spotify:album:sunrise'}]}})
    client = AlbumClient()
    report = import_spotify_library(store, raw, client, account, 100)
    assert report['albums_skipped'] == 1
    assert report['albums_imported'] == report['albums_unmatched'] == 0
    assert report['details']['albums'][0]['reason'] == 'already_in_library'
    assert client.searches == client.album_ratings == []
    assert import_spotify_library(store, raw, client, other, 101)['albums_unmatched'] == 1
    assert client.searches


def test_album_preview_detects_ambiguity_before_any_save_and_keeps_confirmed_release(store):
    iid = store.accounts.upsert_account("Main", None, True)
    client = AlbumClient()
    alternate = {**client.results["One Artist"][0], "browseId": "MPRE-alternate"}
    client.results["One Artist"].append(alternate)
    prepared = prepare_spotify_library(load_spotify_library(album_zip("One", "Two")), client,
                                       store=store, account_id=iid)
    assert [a["resolution"]["status"] for a in prepared["albums"]] == ["ambiguous", "matched"]
    assert prepared["albums"][0]["resolution"]["match"] is None
    assert client.album_ratings == [] and store.collection.get_saved_albums() == []
    # Confirmation uses the reviewed release even if search results subsequently change.
    client.results = {}
    report = import_spotify_library(store, None, client, iid, 100, prepared=prepared)
    assert report["albums_imported"] == report["albums_unmatched"] == 1
    assert report["details"]["albums"][0]["reason"] == "ambiguous"
    assert client.album_ratings == [("OLAK-Two", "LIKE")]
    assert client.searches == ["One Artist", "Two Artist"]


def test_repeated_search_rows_do_not_make_a_release_ambiguous():
    client = AlbumClient()
    client.results["One Artist"] *= 3
    prepared = prepare_spotify_library(load_spotify_library(album_zip("One")), client)
    resolution = prepared["albums"][0]["resolution"]
    assert resolution["status"] == "matched"
    assert len(resolution["candidates"]) == 1


def test_album_accepts_grouped_complete_credits_but_not_another_performer():
    from yt_playlist.controllers.spotify_library_albums import album_candidates
    source = {'title': 'Uninvisible', 'artist': 'Medeski, Martin & Wood'}
    candidates = album_candidates([
        {'browseId': 'right', 'title': 'Uninvisible', 'artists': [{'name': 'Medeski Martin & Wood'}]},
        {'browseId': 'wrong', 'title': 'Uninvisible', 'artists': [{'name': 'Medeski & Martin Wood Trio'}]},
    ], source)
    assert {row['browse_id']: row['confident'] for row in candidates} == {'right': True, 'wrong': False}


def test_redundant_album_artist_prefix_is_recognized_in_matching_and_saved_scope():
    from yt_playlist.controllers.spotify_library_albums import (
        _album_artist,
        _album_skip_reason,
        _album_title,
        album_candidates,
    )
    source = {'title': 'John Digweed - Live in South Beach', 'artist': 'John Digweed'}
    candidates = album_candidates([
        {'browseId': 'right', 'title': 'Live in South Beach', 'artists': [{'name': 'John Digweed'}]},
        {'browseId': 'wrong', 'title': 'Other Artist - Live in South Beach', 'artists': [{'name': 'John Digweed'}]},
    ], source)
    assert {row['browse_id']: row['confident'] for row in candidates} == {'right': True, 'wrong': False}
    editions = {_album_title('Live in South Beach', 'John Digweed'): {_album_artist('John Digweed')}}
    assert _album_skip_reason(source, set(), editions) == 'already_in_library'


def test_album_import_rejects_unidentified_deleted_occurrence_before_provider_write(store):
    iid = store.accounts.upsert_account('Main', None, True)
    client = AlbumClient()
    client._albums['MPRE-One']['tracks'][0]['title'] = '[Deleted video]'
    report = import_spotify_library(store, album_zip('One', 'Two'), client, iid, 100)
    assert report['albums_unmatched'] == report['albums_imported'] == 1
    assert client.album_ratings == [('OLAK-Two', 'LIKE')]
    assert [album['title'] for album in store.collection.get_saved_albums()] == ['Two']


@pytest.mark.parametrize('title', ['Siamese Dream (2011 - Remaster)',
                                 'Siamese Dream (2025 30th Anniversary Remaster)'])
def test_numbered_remaster_suffix_is_a_release_edition(title):
    from yt_playlist.controllers.spotify_library_albums import album_candidates
    candidate, = album_candidates([{'browseId': 'remaster', 'title': title,
        'artists': [{'name': 'Smashing Pumpkins'}]}],
        {'title': 'Siamese Dream', 'artist': 'The Smashing Pumpkins'})
    assert candidate['confident']
    live, = album_candidates([{'browseId': 'live', 'title': 'Siamese Dream (Live)',
        'artists': [{'name': 'Smashing Pumpkins'}]}],
        {'title': 'Siamese Dream', 'artist': 'The Smashing Pumpkins'})
    assert not live['confident']


@pytest.mark.parametrize('different', [False, True])
def test_equivalent_album_reissues_use_tracklists_and_keep_different_editions_ambiguous(different):
    client = AlbumClient()
    client.results['One Artist'].append({**client.results['One Artist'][0], 'browseId': 'regional'})
    client._albums['regional'] = {**client._albums['MPRE-One'], 'audioPlaylistId': 'OLAK-regional',
        'tracks': [_track('regional-song', 'Different song' if different else 'One song', 'Artist',
                          album='One', dur=180)]}
    client._albums['MPRE-One']['tracks'][0]['duration_seconds'] = 180
    resolution = prepare_spotify_library(load_spotify_library(album_zip('One')), client)['albums'][0]['resolution']
    assert resolution['status'] == ('ambiguous' if different else 'matched')


def test_ambiguity_includes_confident_releases_beyond_display_limit():
    client = AlbumClient()
    client.results["One Artist"] = [
        {**client.results["One Artist"][0], "browseId": f"MPRE-{index}"} for index in range(8)]
    resolution = prepare_spotify_library(load_spotify_library(album_zip("One")), client)["albums"][0]["resolution"]
    assert resolution["status"] == "ambiguous" and resolution["match"] is None
    assert len(resolution["candidates"]) == 8


def test_export_release_year_prevents_confident_wrong_year():
    client = AlbumClient()
    parsed = load_spotify_library(_zip({"YourLibrary.json": {"albums": [{
        "album": "One", "artist": "Artist", "releaseDate": "1990-01-01"}]}}))
    assert parsed["albums"][0]["year"] == "1990"
    assert prepare_spotify_library(parsed, client)["albums"][0]["resolution"]["status"] == "unmatched"


def test_preview_and_import_deduplicate_only_within_the_destination(store):
    first = store.accounts.upsert_account("First", None, True)
    second = store.accounts.upsert_account("Second", None, False)
    client = AlbumClient()
    raw = album_zip("One")
    assert import_spotify_library(store, raw, client, first, 100)["albums_imported"] == 1
    client.searches.clear()
    own = prepare_spotify_library(load_spotify_library(raw), client, store=store, account_id=first)
    assert own["albums"][0]["resolution"]["status"] == "skipped"
    assert client.searches == []
    other = prepare_spotify_library(load_spotify_library(raw), client, store=store, account_id=second)
    assert other["albums"][0]["resolution"]["status"] == "matched"
    assert import_spotify_library(store, None, client, second, 101, prepared=other)["albums_imported"] == 1
    assert client.album_ratings == [("OLAK-One", "LIKE")] * 2


@pytest.mark.parametrize("failure", ["lookup", "save"])
def test_failure_between_successes_is_isolated_and_retry_keeps_successes(store, monkeypatch, failure):
    monkeypatch.setattr("yt_playlist.controllers.spotify_library.with_retry", lambda operation: operation())
    iid = store.accounts.upsert_account("Main", None, True)
    client = AlbumClient()
    failed = client.failed_searches if failure == "lookup" else client.failed_saves
    failed.add("Two Artist" if failure == "lookup" else "OLAK-Two")
    report = import_spotify_library(store, album_zip("One", "Two", "Three"), client, iid, 100)
    assert report["albums_imported"] == 2 and report["albums_unmatched"] == 1
    assert [row["status"] for row in report["details"]["albums"]] == ["imported", "unmatched", "imported"]
    assert {row["browse"] for row in store.collection.get_saved_albums(account_id=iid)} == {"MPRE-One", "MPRE-Three"}
    failed.clear()
    again = import_spotify_library(store, album_zip("One", "Two", "Three"), client, iid, 101)
    assert again["albums_imported"] == 1 and again["albums_skipped"] == 2
    assert client.album_ratings == [("OLAK-One", "LIKE"), ("OLAK-Three", "LIKE"), ("OLAK-Two", "LIKE")]


def test_catalog_fallback_uses_youtube_candidate_and_does_not_fabricate_listens(store):
    iid = store.accounts.upsert_account("Main", None, True)
    client = AlbumClient()
    del client._albums["MPRE-One"]["title"]
    del client._albums["MPRE-One"]["artists"]
    client.results["ONE Artist"] = client.results["One Artist"]
    report = import_spotify_library(store, album_zip("ONE"), client, iid, 100)
    assert report["albums_imported"] == 1
    assert store.collection.get_saved_albums()[0]["title"] == "One"
    assert report["details"]["albums"][0]["title"] == "ONE"
    assert store.history.play_events_since(0) == []
    assert store.history.listening_day_counts() == {}
