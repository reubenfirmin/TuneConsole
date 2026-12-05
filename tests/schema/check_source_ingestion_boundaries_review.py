"""Independent metadata preservation through the normal Mix Tape save route."""

import json

from fastapi.testclient import TestClient
import pytest

from yt_playlist.web.app import create_app


@pytest.mark.parametrize('already_known', [False, True], ids=['new-source', 'known-source'])
def test_mix_save_retains_exact_supplied_source_evidence(store, already_known, record_property):
    video = 'review-source'
    title, artist = 'Source evidence song', 'Artist, Guest'
    if already_known:
        store.tracks.upsert_track(video, title, artist, duration_s=180, available=True)
    supplied = {
        'video_id': video, 'title': title, 'artist': artist,
        'album': 'Exact release', 'album_browse_id': 'MPREsourceRelease',
        'artist_browse_id': 'UCsourceArtist0001',
        'credits': [{'name': 'Artist', 'id': 'UCsourceArtist0001'},
                    {'name': 'Guest', 'id': 'UCsourceGuest00002'}],
        'duration_s': 180, 'available': 1, 'video_type': 'MUSIC_VIDEO_TYPE_ATV',
    }
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        response = client.post('/home/generate', data={
            'name': 'Source evidence mix', 'tracks': json.dumps([supplied]),
            'mix_card': '1', 'launch_id': f'known-source-{already_known}',
        }, headers={'HX-Request': 'true'})
    assert response.status_code == 200
    result = response.json()
    record_property('save_response', json.dumps(result))
    assert result['added'] == 1 and result['pending'] is True
    playlist, = store.playlists.get_playlists()
    saved = store.playlists.device_playlist(playlist.id)
    assert len(saved['entries']) == 1
    source = store.conn.execute('''
        SELECT id,recording_id,album,album_browse_id,artist_browse_id,video_type,available
        FROM track_sources WHERE video_id=?
    ''', (video,)).fetchone()
    observed = dict(source)
    observed['credits'] = [(row['credit'], row['browse_id'])
                           for row in store.artists.track_credits(source['id'])]
    record_property('saved_source', json.dumps(observed))
    assert saved['entries'][0]['recording_id'] == source['recording_id']
    assert {field: observed[field] for field in (
        'album', 'album_browse_id', 'artist_browse_id', 'video_type', 'available',
    )} == {field: supplied[field] for field in (
        'album', 'album_browse_id', 'artist_browse_id', 'video_type', 'available',
    )}
    assert observed['credits'] == [('Artist', 'UCsourceArtist0001'),
                                   ('Guest', 'UCsourceGuest00002')]
