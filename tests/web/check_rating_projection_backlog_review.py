"""FIFO local writes continue while earlier observation attribution is working."""
import json
from threading import Event

from fastapi.testclient import TestClient

from tests.test_rating_capture import eventually
from yt_playlist.core import playback_feedback
from yt_playlist.web.app import create_app


def test_rating_sql_finishes_before_older_observation_read_is_released(file_backed_store, monkeypatch, record_property):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('older-song', 'Earlier playback', 'Artist', duration_s=180)
    store.tracks.upsert_track('rated-song', 'Chosen song', 'Artist', duration_s=180)
    recording = store.tracks.recording_for_source('rated-song')
    store.playback_feedback.capture('player', account, {
        'kind': 'rate', 'videoId': 'older-song',
        'url': 'https://music.youtube.com/youtubei/v1/like/like',
        'body': json.dumps({'target': {'videoId': 'older-song'}}),
        'phase': 'settled', 'success': True, 'httpStatus': 200}, 100.)
    entered, release = Event(), Event()
    attribute = playback_feedback._attribute
    report = {'controlled': 'Private full app, one older observation read held; no remote clients'}

    def held_attribute(subject, row, result):
        if row['kind'] == 'player' and row['body']['videoId'] == 'older-song':
            report['held_read_query_only'] = subject.conn.execute('PRAGMA query_only').fetchone()[0]
            entered.set()
            assert release.wait(20)
        return attribute(subject, row, result)

    monkeypatch.setattr(playback_feedback, '_attribute', held_attribute)
    app = create_app(store, dict, now_fn=lambda: 200., background_work=False)
    with TestClient(app, base_url='http://localhost') as http:
        try:
            assert entered.wait(5)
            earlier, = store.player_events.player_events_since(0, 'rate')
            assert earlier['video_id'] == 'older-song'
            report['earlier_frontend_update_persisted'] = True
            response = http.post(f'/track/recording/{recording}/rating', data={'status': 'LIKE'})
            report['capture'] = {'status': response.status_code, 'body': response.json()}
            assert report['capture'] == {'status': 200, 'body': {
                'ok': True, 'recording_id': recording, 'status': 'LIKE'}}
            report['shared_reader'] = http.get(f'/track/recording/{recording}/rating').json()
            assert report['shared_reader']['status'] == 'LIKE'
            report['foreground_writer_available'] = app.state.ctx.work.command(lambda: True)
            assert report['foreground_writer_available'] is True
            # The requirement concerns independence from the read's completion.
            # This timeout bounds the probe; it is not a new performance target.
            eventually(lambda: store.tracks.repository.recording_rating_status(recording) == 'LIKE')
            assert not release.is_set()
        finally:
            report['sql_before_read_release'] = store.tracks.repository.recording_rating_status(recording)
            report['pending_before_read_release'] = [
                {'kind': row['kind'], 'projected': row.get('projected', False)}
                for row in store.choice_capture.file.rows()]
            release.set()
            eventually(lambda: store.tracks.repository.recording_rating_status(recording) == 'LIKE')
            report['sql_after_read_release'] = store.tracks.repository.recording_rating_status(recording)
            record_property('observed', json.dumps(report))
