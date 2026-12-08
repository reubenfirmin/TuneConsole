"""Generated playlist ingestion retains evidence for existing source identities."""
import pytest

from yt_playlist.composition.music_api_composition import music_api
from yt_playlist.library.recording_playlists import save_generated
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('corrected', [False, True])
def test_known_generated_source_retains_evidence_and_listener_choices(store, corrected):
    source = store.tracks.upsert_track('known-video', 'Song', 'Artist, Guest', duration_s=180, available=True)
    recording = store.tracks.catalog_subject(source)['recording_id']
    if corrected:
        store.metadata_choices.choose(source, 'album', '')
        store.metadata_choices.choose(source, 'artist_browse_id', 'UCchosenArtist')
        store.metadata_choices.choose(source, 'video_type', 'MUSIC_VIDEO_TYPE_UGC')
    track = {'video_id': 'known-video', 'title': 'Song', 'artist': 'Artist, Guest',
             'album': 'Release', 'album_browse_id': 'MPREsourceRelease',
             'artist_browse_id': 'UCsourceArtist', 'duration_s': 180,
             'video_type': 'MUSIC_VIDEO_TYPE_ATV', 'available': True,
             'credits': [{'name': 'Artist', 'id': 'UCsourceArtist'},
                         {'name': 'Guest', 'id': 'UCsourceGuest'}]}
    app = create_app(store, dict, background_work=False)
    playlist = save_generated(store, music_api(app.state.ctx), 'Mix', [track], now=100)
    saved, = store.playlists.device_playlist(playlist)['entries']
    assert saved['track_source_id'] == source and saved['recording_id'] == recording
    row = store.conn.execute('''SELECT effective_album,album_browse_id,effective_artist_browse_id,
        effective_video_type FROM track_sources WHERE id=?''', (source,)).fetchone()
    assert tuple(row) == (('', 'MPREsourceRelease', 'UCchosenArtist', 'MUSIC_VIDEO_TYPE_UGC') if corrected
                          else ('Release', 'MPREsourceRelease', 'UCsourceArtist', 'MUSIC_VIDEO_TYPE_ATV'))
    assert [(credit['credit'], credit['browse_ids']) for credit in store.artists.track_credits(source)] == [
        ('Artist', ['UCsourceArtist']), ('Guest', ['UCsourceGuest'])]
    # A later sparse selection must not erase the release or structured credits
    # already retained, or issue a new duration-provider request for this source.
    save_generated(store, music_api(app.state.ctx), 'Again', [{
        'video_id': 'known-video', 'title': 'Song', 'artist': 'Artist, Guest',
        'album': '',
    }], now=101, duration_lookup=lambda _: pytest.fail('Known source needs no new duration lookup'))
    after = store.conn.execute('''SELECT effective_album,album_browse_id,effective_artist_browse_id,
        effective_video_type FROM track_sources WHERE id=?''', (source,)).fetchone()
    assert tuple(after) == tuple(row)
    assert [(credit['credit'], credit['browse_ids']) for credit in store.artists.track_credits(source)] == [
        ('Artist', ['UCsourceArtist']), ('Guest', ['UCsourceGuest'])]
