"""First Sounds' ordinary heartbeat must acquire remotely and publish locally."""
from threading import Event, get_ident

from tests.web.test_first_sounds import setup_stream


def test_heartbeat_continues_saved_playlist_through_background_finalization(
        file_backed_store, monkeypatch, record_property):
    store = file_backed_store
    stream, ctx, client, playing, observations, _ = setup_stream(store, monkeypatch)
    ctx.work.coordinator.writer = store
    store.tracks.upsert_track('v3', 'Song 3', 'Artist', duration_s=200, available=True)
    finished = Event()
    acquisitions, publications = [], []
    append = client.add_playlist_items
    save = store.radio_checkpoints.repository.save_first_sounds
    maintain = stream.maintain

    def append_observed(*args, **kwargs):
        acquisitions.append((store.conn.execute('PRAGMA query_only').fetchone()[0],
                             ctx.work.coordinator.current, get_ident()))
        return append(*args, **kwargs)

    def save_observed(*args, **kwargs):
        publications.append((store.conn.execute('PRAGMA query_only').fetchone()[0],
                             ctx.work.coordinator.current, get_ident()))
        return save(*args, **kwargs)

    def maintain_observed():
        try:
            return maintain()
        finally:
            finished.set()

    monkeypatch.setattr(client, 'add_playlist_items', append_observed)
    monkeypatch.setattr(store.radio_checkpoints.repository, 'save_first_sounds', save_observed)
    monkeypatch.setattr(stream, 'maintain', maintain_observed)
    playlist = stream.state['playlist']
    try:
        stream.prepare()
        assert finished.wait(10), 'The heartbeat did not finish its admitted worker'
        assert ctx.work.wait(5)
        assert acquisitions == [(1, True, acquisitions[0][2])]
        assert publications and all(item[:2] == (0, True) for item in publications)
        assert {item[2] for item in acquisitions + publications} == {acquisitions[0][2]}
        assert [row['videoId'] for row in client.get_playlist(playlist)['tracks']] == ['v0', 'v1', 'v2', 'v3']
        saved = store.radio_checkpoints.first_sounds()
        assert saved['playlist'] == playlist
        assert [track['video_id'] for track in saved['tracks']] == ['v0', 'v1', 'v2', 'v3']
        assert saved['pending'] is None
        assert observations[-1].refresh
        assert playing['video_id'] == 'v0' and playing['playlist_ytm_id'] == playlist
        assert store.settings.get_setting('radio_current_session') is None
        record_property('entry_point', 'FirstSounds.prepare -> start_worker -> run_worker -> maintain')
        record_property('remote_append_query_only', acquisitions[0][0])
        record_property('checkpoint_query_only', [item[0] for item in publications])
        record_property('saved_videos', [track['video_id'] for track in saved['tracks']])
    finally:
        ctx.work.close_admission()
        ctx.work.coordinator.shutdown()
        assert ctx.work.coordinator.join(5)
