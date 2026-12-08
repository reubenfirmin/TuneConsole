"""Direct album import saves only unambiguous releases to the selected account."""
import json

import pytest
from fastapi.testclient import TestClient

from tests.test_spotify_album_import import AlbumClient, album_zip
from tests.home_fixture_support import home_page_bytecode, without_metadata_providers
from tests.store_fixture_support import (
    _file_consumer_store, bounded_consumer_schema, native_sql_calls, without_query_timing,
)
from tests.web_consumer_support import install_routes
from tests.web.test_spotify_data_route import _import_library, _wait_for_library_job
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.usefixtures('without_query_timing')


@pytest.fixture(scope='module')
def album_import_schema():
    with bounded_consumer_schema(()) as schema:
        yield schema


@pytest.fixture
def store(tmp_path, album_import_schema, native_sql_calls):
    # Confirmation still executes actual worker lifetime admission, SQL and
    # files with fresh readers; per-query handle diagnostics have other owners.
    with _file_consumer_store(tmp_path, album_import_schema) as database:
        yield database


@pytest.fixture(autouse=True)
def album_import_routes(monkeypatch, without_metadata_providers, home_page_bytecode):
    from yt_playlist.web import app as webapp

    install_routes(monkeypatch, 'setup')
    monkeypatch.setattr('yt_playlist.providers.musicbrainz.linked_releases', lambda url: [])
    templates = webapp.Jinja2Templates

    def compiled_templates(*args, **kwargs):
        result = templates(*args, **kwargs)
        # App recreation keeps private globals and live rendering. Reuse only
        # source-checked compiled code; the first request pays compilation.
        result.env.bytecode_cache = home_page_bytecode
        return result

    monkeypatch.setattr(webapp, 'Jinja2Templates', compiled_templates)


def web_client(store, clients):
    return TestClient(create_app(store, lambda: clients, now_fn=lambda: 1000,
                                 background_work=False), base_url="http://127.0.0.1:8123")



def test_album_destination_report_and_retry(store):
    first = store.accounts.upsert_account("First", None, True)
    second = store.accounts.upsert_account("Destination", None, False)
    clients = {first: AlbumClient(), second: AlbumClient()}
    with web_client(store, clients) as web:
        job = _import_library(web, store, second, payload=album_zip("One"), indices=())
        assert job["report"]["albums_imported"] == 1
        assert clients[first].album_ratings == []
        assert clients[second].album_ratings == [("OLAK-One", "LIKE")]
        assert store.collection.get_saved_albums(account_id=first) == []
        assert len(store.collection.get_saved_albums(account_id=second)) == 1
    with web_client(store, clients) as web:
        report = web.get("/import/spotify-library/report")
        assert 'Spotify import results' in report.text
        assert '<table>' not in report.text and 'Album saved' not in report.text
        assert web.post("/import/spotify-library/delete-report", follow_redirects=False).status_code == 303
        retry = _import_library(web, store, second, payload=album_zip("One"), indices=())
        assert retry["report"]["albums_skipped"] == 1
        assert clients[second].album_ratings == [("OLAK-One", "LIKE")]


def test_ambiguous_album_is_not_guessed_and_is_downloadable(store):
    iid = store.accounts.upsert_account("Destination", None, True)
    remote = AlbumClient()
    remote.results["One Artist"].append({**remote.results["One Artist"][0], "browseId": "MPRE-alternate"})
    remote._albums["MPRE-alternate"] = {**remote._albums["MPRE-One"], "audioPlaylistId": "OLAK-alternate",
        'tracks': [{**track, 'title': 'Different performance'} for track in remote._albums['MPRE-One']['tracks']]}
    with web_client(store, {iid: remote}) as web:
        job = _import_library(web, store, iid, payload=album_zip("One"), indices=())
        assert job["report"]["albums_unmatched"] == 1
        assert not remote.album_ratings and not remote.created
        sheet = web.get("/import/spotify-library/unimported.csv").text
        assert "One" in sheet and "Artist" in sheet
        assert "Several different recordings match" in sheet
