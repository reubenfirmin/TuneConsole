"""Concurrent catalog admission, repeated playlist reads and partial imports."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from yt_playlist.core.worker_coordinator import WorkerCoordinator, URGENT


def song(video, **values):
    return dict(video_id=video, title=video, artist='Artist', duration_s=180,
                credits=[{'name': 'Artist', 'id': 'performer'}], **values)


def test_playlist_video_batch_matches_once_and_preserves_occurrences(store, monkeypatch):
    reads = []
    local = store.tracks.local_sources
    monkeypatch.setattr(local, 'has_local_sources', lambda: True)
    monkeypatch.setattr(local, 'local_youtube_metadata_sources', lambda videos: reads.append(videos) or [])
    videos = [song(str(i), album='Album', recording_reference=f'slot-{i}') for i in range(7)]
    videos.append(dict(videos[0], recording_reference='repeat'))
    entries = store.playlists.video_entries(iter(videos))
    assert reads == [tuple(str(i) for i in range(7))]
    assert [ref for _, _, ref in entries] == [v['recording_reference'] for v in videos]
    assert entries[0][:2] == entries[-1][:2]
    ids = store.tracks.track_ids_for_videos([v['video_id'] for v in videos])
    assert [source for source, _, _ in entries] == [ids[v['video_id']] for v in videos]
    reads.clear()
    assert store.playlists.video_entries(videos) == entries
    assert not reads


def test_unchanged_playlist_reuses_order_and_only_writes_changed_sources(store, monkeypatch):
    items = [song(video, library=False, album_browse_id='release', album='Album') for video in ('a', 'b', 'a')]
    tracks = store.tracks
    expected = tracks.upsert_tracks_batch(items)
    original = tracks._publish_track
    writes = []

    def observe(**item):
        writes.append(item['video_id'])
        return original(**item)

    monkeypatch.setattr(tracks, '_publish_track', observe)
    assert tracks.upsert_tracks_batch(items) == expected
    assert not writes
    items[1]['duration_s'] += 1
    assert tracks.upsert_tracks_batch(items) == expected
    assert writes == ['b']
    items[0]['credits'][0]['id'] = 'new-performer'
    assert tracks.upsert_tracks_batch(items) == expected
    assert writes == ['b', 'a', 'a']
    assert expected[0] == expected[2]


def test_repeat_reconciles_unresolved_listens_without_claiming_a_different_video(store, monkeypatch):
    tracks = store.tracks
    item = song('video', library=False)
    entry, = tracks.upsert_tracks_batch([item])
    subject = tracks.catalog_subject(entry)
    account = store.accounts.upsert_account('Main', None, True)
    key = subject['identity_key']
    with store.conn:
        store.conn.executemany('''INSERT INTO play_events(
            account_id,raw_identity_key,unresolved_subject_key,video_id,played_at) VALUES (?,?,?,?,?)''',
            [(account, key, '@unresolved-video:other', 'other', 10),
             (account, key, '@unresolved-video:video', 'video', 20),
             (account, key, key, None, 30)])
    assert tracks.upsert_tracks_batch([item]) == [entry]
    assert [r[0] for r in store.conn.execute('SELECT recording_id FROM play_events ORDER BY played_at')] == [
        None, subject['recording_id'], subject['recording_id']]
    monkeypatch.setattr(tracks, '_publish_track', lambda **kw: pytest.fail('only the other video is unresolved'))
    assert tracks.upsert_tracks_batch([item]) == [entry]


def test_ambiguous_listen_does_not_republish_either_source(store, monkeypatch):
    tracks = store.tracks
    item = song('video', library=False)
    entry, = tracks.upsert_tracks_batch([item])
    key = tracks.catalog_subject(entry)['identity_key']
    other = dict(item, video_id='alternative')
    second, = tracks.upsert_tracks_batch([other])
    account = store.accounts.upsert_account('Main', None, True)
    with store.conn:
        store.conn.execute('''INSERT INTO play_events(
            account_id,raw_identity_key,unresolved_subject_key,played_at) VALUES (?,?,?,?)''',
            (account, key, key, 10))
    monkeypatch.setattr(tracks, '_publish_track', lambda **kw: pytest.fail('ambiguous listen'))
    assert tracks.upsert_tracks_batch([item, other]) == [entry, second]
    assert store.conn.execute('SELECT recording_id FROM play_events').fetchone()[0] is None


@pytest.mark.parametrize('album', [None, 'release'])
def test_repeated_year_evidence_and_year_only_changes(store, monkeypatch, album):
    tracks = store.tracks
    item = song('video', library=False, album_browse_id=album, year=1990, created_at=10)
    expected = tracks.upsert_tracks_batch([item])
    retain, years = tracks.retain_youtube_year, []

    def observe(entry, video, year, **kwargs):
        years.append(year)
        retain(entry, video, year, **kwargs)

    monkeypatch.setattr(tracks, 'retain_youtube_year', observe)
    monkeypatch.setattr(tracks, '_publish_track', lambda **kw: pytest.fail('source did not change'))
    assert tracks.upsert_tracks_batch([dict(item, created_at=20)]) == expected
    assert not years
    assert tracks.upsert_tracks_batch([dict(item, year=1991, created_at=30),
                                       dict(item, created_at=40)]) == expected * 2
    assert years == [1991, 1990]


def test_failed_batch_runs_hooks_for_committed_prefix(store, monkeypatch):
    tracks = store.tracks
    years, matched, starts = [], [], []
    monkeypatch.setattr(tracks, 'retain_youtube_year', lambda entry, video, *a, **kw: years.append(video))
    monkeypatch.setattr(tracks, 'associate_local_metadata', lambda now, video: matched.extend(video))
    monkeypatch.setattr(tracks, 'first_sounds', starts.append)
    with pytest.raises(ValueError, match='Availability'):
        tracks.upsert_tracks_batch([song('good', year=1999, created_at=10), song('bad', available=-1)])
    assert years == matched == ['good']
    assert starts == [10]
    assert set(tracks.track_ids_for_videos(['good', 'bad'])) == {'good'}


def test_concurrent_single_admission_does_not_join_another_import(store, monkeypatch):
    tracks = store.tracks
    paused, resume = Event(), Event()
    publish = tracks._publish_track
    matches = []

    def pause(*args, **kwargs):
        if kwargs.get('video_id') == 'second':
            paused.set()
            assert resume.wait(10)
        return publish(*args, **kwargs)

    monkeypatch.setattr(tracks, '_publish_track', pause)
    monkeypatch.setattr(tracks, 'associate_local_metadata', lambda now, video: matches.append(video))
    with ThreadPoolExecutor(1) as executor:
        batch = executor.submit(tracks.upsert_tracks_batch, [song('first'), song('second')])
        try:
            assert paused.wait(10)
            tracks.upsert_track('outside', 'Outside', 'Artist')
            assert matches == ['outside']
        finally:
            resume.set()
        assert len(batch.result()) == 2
    assert matches == ['outside', ('first', 'second')]


def test_one_local_comparison_on_reader_leaves_writer_available(store, monkeypatch):
    tracks = store.tracks
    coordinator = WorkerCoordinator(store)
    entered, resume = Event(), Event()
    reads = []

    def sources(videos):
        assert store.conn.execute('PRAGMA query_only').fetchone()[0]
        reads.append(videos)
        entered.set()
        assert resume.wait(10)
        return []

    monkeypatch.setattr(tracks.local_sources, 'has_local_sources', lambda: True)
    monkeypatch.setattr(tracks.local_sources, 'local_youtube_metadata_sources', sources)
    batch = coordinator.submit(lambda: tracks.upsert_tracks_batch([song('one'), song('two')]))
    try:
        assert entered.wait(10)
        coordinator.submit(lambda: store.history.publish_listen_progress(5, 5), priority=URGENT).result(5)
        assert not batch.done()
        resume.set()
        assert len(batch.result(10)) == 2
        assert reads == [('one', 'two')]
    finally:
        resume.set()
        coordinator.shutdown()
        assert coordinator.join(10)
