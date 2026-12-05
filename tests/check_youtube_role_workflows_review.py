"""Independent role checks through import and local-identification consumers."""
from types import SimpleNamespace

import pytest
import requests

from tests.conftest import FakeClient
from tests.providers.test_youtube_music_search import (
    ARTIST, CHANNEL, VIDEO, captured_access, credit, renderer,
)
from tests.test_spotify_library_import import _zip
from yt_playlist.integrations.youtube_music_access import YouTubeMusicAccess
from yt_playlist.library import local_identification_fallback
from yt_playlist.library.spotify_library import import_spotify_library
from yt_playlist.providers import musicbrainz, spotify


class RawSearchClient(FakeClient):
    def search(self, query, filter='songs', **options):
        if filter != 'videos':
            return []
        # Leave parsing to the real SDK; the outer application access object
        # alone converts the parsed roles into a matcher description.
        sdk = captured_access(renderer())._provider
        rows = sdk.search(query, filter=filter, **options)
        self._catalog.update({row['videoId']: row for row in rows})
        return rows


def test_raw_roles_reach_saved_import_receipt_and_fresh_client(store, monkeypatch):
    monkeypatch.setattr(requests.Session, 'request',
                        lambda *args, **kwargs: pytest.fail('Unexpected provider network request'))
    monkeypatch.setattr(spotify, 'track_metadata', lambda uri: {
        'title': 'Psychic Attack', 'artists': [{'name': 'Rod Modell'}], 'duration_s': 366.106})
    raw = _zip({'Playlist.json': {'playlists': [{'name': 'Role review', 'items': [
        {'track': {'trackName': 'Psychic Attack', 'artistName': 'Rod Modell',
                   'albumName': 'Captagon', 'trackUri': 'spotify:track:psychic'}}]}]}})
    account = store.accounts.upsert_account('main', None, True)
    provider = RawSearchClient()
    client = YouTubeMusicAccess(provider)
    result = import_spotify_library(store, raw, client, account, 100)
    assert result['tracks_imported'] == 1
    playlist, = store.playlists.get_playlists()
    assert store.playlists.repository.confirmed_facts(playlist.id)['videos'] == [VIDEO]
    saved = store.tracks.track_detail(VIDEO)
    assert (saved['title'], saved['artist'], saved['mb_recording_id']) == (
        'Psychic Attack', 'ROD MODELL', None)
    receipt, = store.settings.spotify_transfer_receipts(account).values()
    comparison, = [row for row in receipt['decisions'][0]['comparisons'] if row['video_id'] == VIDEO]
    assert comparison['provider_title'] == 'ROD MODELL - Psychic Attack'
    assert comparison['uploaders'][0]['name'] == 'A I X E L E N T'
    assert comparison['provider_artists'] == comparison['uploaders']
    assert comparison['metadata_basis'] == 'video_title'
    again = import_spotify_library(store, raw, YouTubeMusicAccess(provider), account, 101)
    assert again['tracks_imported'] == 0
    assert len(provider.created) == 1
    retained, = store.settings.spotify_transfer_receipts(account).values()
    assert retained['decisions'][0]['comparisons'] == receipt['decisions'][0]['comparisons']


def test_mixed_performer_and_uploader_never_infers_title_prefix():
    runs = [credit('Actual Performer', 'UCActualPerformer', ARTIST), {'text': ' & '},
            credit('Uploader', 'UCUploader', CHANNEL), {'text': ' & '},
            credit('Unspecified', 'UCUnspecified', None)]
    result, = captured_access(renderer(title='Wrong Artist - Psychic Attack', credits=runs)).search(
        'Psychic Attack', filter='videos')
    assert result['title'] == 'Wrong Artist - Psychic Attack'
    assert result['artists'] == [{'name': 'Actual Performer', 'id': 'UCActualPerformer', 'pageType': ARTIST}]
    assert result['uploaders'][0]['name'] == 'Uploader'
    assert result['unclassified_credits'][0]['name'] == 'Unspecified'
    assert 'metadata_basis' not in result


def test_local_fallback_resumes_raw_role_search_without_adopting_upload_identity(monkeypatch):
    monkeypatch.setattr(requests.Session, 'request',
                        lambda *args, **kwargs: pytest.fail('Unexpected provider network request'))
    monkeypatch.setattr(musicbrainz, 'recording_candidates', lambda *args, **kwargs: [])
    client = YouTubeMusicAccess(RawSearchClient())
    music = SimpleNamespace(store=object(), now=lambda: 100, youtube=lambda: client)
    row = {'title': 'Psychic Attack', 'artist': 'Rod Modell', 'duration': 366.106, 'tagged': True}
    result = local_identification_fallback.resolve(music, row, {'reason': 'no_match'})
    assert 'identification' not in result
    progress = result['identity_evidence']['fallback']
    assert progress['complete'] and progress['youtube_checked']
    hint, = progress['youtube_hints']
    assert hint['video_id'] == VIDEO
    assert hint['artist'] == 'ROD MODELL'
    assert hint['provider_title'] == 'ROD MODELL - Psychic Attack'
    assert hint['uploaders'][0]['name'] == 'A I X E L E N T'
    music.youtube = lambda: pytest.fail('Completed fallback must reuse saved evidence')
    assert local_identification_fallback.resolve(music, row, result['identity_evidence']) == {
        'identity_evidence': result['identity_evidence']}
