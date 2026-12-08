"""Reject unusable imports before they can replace a working guest session."""
import pytest
from fastapi.testclient import TestClient

from tests.web.test_taste_share import profile
from yt_playlist.library.taste_share import encode_profile
from yt_playlist.web.app import create_app


@pytest.mark.parametrize(('field', 'value'), [
    ('version_groups', {'one': 17}),
    ('vibes', {'one': {'relax': '0.8'}}),
    ('artist_ids', 17),
    ('muted_artists', [None]),
    ('suppressed_keys', [[]]),
])
@pytest.mark.parametrize('existing_guest', [False, True])
def test_invalid_archive_preserves_guest_and_usable_mix_and_radio(store, field, value, existing_guest):
    app = create_app(store, lambda: {}, now_fn=lambda: 1000, background_work=False)

    class Player:
        async def play(self, entries):
            self.entries = entries
            return {'status': 'playing'}

    player = Player()
    app.state.ctx.music_player = player
    with TestClient(app, base_url='http://127.0.0.1') as http:
        if existing_guest:
            assert http.post('/share/open', files={
                'file': ('friend.tctaste', encode_profile(profile()))}).status_code == 200
        previous = app.state.ctx.guest_profile
        before = previous.radio_entries() if previous else None
        invalid = profile()
        if field in ('muted_artists', 'suppressed_keys'):
            invalid['taste'][field] = value
        elif field == 'artist_ids':
            invalid['catalog'][0][field] = value
        else:
            invalid[field] = value

        response = http.post('/share/open', files={
            'file': ('invalid.tctaste', encode_profile(invalid))})
        assert response.status_code == 200
        assert 'The taste share has invalid' in response.text
        assert app.state.ctx.guest_profile is previous
        assert http.get('/share').status_code == 200
        if previous:
            assert previous.document == profile()
            assert previous.radio_entries() == before
            assert http.post('/share/play', data={'source': 'mix'}).json() == {'status': 'playing'}
            assert [entry['videoId'] for entry in player.entries] == ['abcdefghijk', 'lmnopqrstuv']
            assert http.post('/share/play', data={'source': 'on_air'}).json() == {'status': 'playing'}
            token = player.entries[0]['guestRadio']
            continued = http.post('/share/continue', json=token)
            assert continued.status_code == 200
            assert continued.json()['entries'][0]['videoId'] == 'lmnopqrstuv'


@pytest.mark.parametrize('kind', ['playlist', 'album'])
def test_text_import_checks_resolved_metadata_before_replacing_guest(store, monkeypatch, kind):
    app = create_app(store, lambda: {}, now_fn=lambda: 1000, background_work=False)
    monkeypatch.setattr('yt_playlist.web.routes.taste_share.track_detail',
                        lambda *args: ({'title': 'First', 'artist': ['Invalid artist value']}, {}))
    with TestClient(app, base_url='http://127.0.0.1') as http:
        assert http.post('/share/open', files={
            'file': ('friend.tctaste', encode_profile(profile()))}).status_code == 200
        previous = app.state.ctx.guest_profile
        rejected = http.post('/share/open', data={'kind': kind}, files={
            'file': ('songs.txt', b'https://music.youtube.com/watch?v=abcdefghijk\n')})
        assert rejected.status_code == 200
        assert 'The taste share has invalid' in rejected.text
        assert app.state.ctx.guest_profile is previous
        assert {song['key'] for song in previous.ranked()} == {'one', 'two'}
        assert {song['key'] for song in previous.radio_rows()} == {'one', 'two'}
