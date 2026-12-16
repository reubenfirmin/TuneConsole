"""Regression tests for #2657, #2658, and #2662 UI page-load efficiency."""
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
import numpy as np
import pytest

from yt_playlist.core import fao
from yt_playlist.core.worker_coordinator import BACKGROUND, WorkerCoordinator
from yt_playlist.library import local_music as local_music_mod
from yt_playlist.rec import embedding_vectors
from yt_playlist.web.app import create_app


def _run_background(store, fn):
    coordinator = WorkerCoordinator(store)
    try:
        return coordinator.submit(fn, name='test-bg-read', priority=BACKGROUND).result(5)
    finally:
        coordinator.shutdown()
        assert coordinator.join(5)


def test_2657_home_and_youtube_track_skip_local_music_catalog(store, monkeypatch):
    iid = store.accounts.upsert_account('main', None, True)
    rid = store.tracks.upsert_track('vid_yt_only', 'YouTube Song', 'YT Artist', 'YT Album', 180, True)
    recording_id = store.tracks.recording_for_source('vid_yt_only')
    pl = store.playlists.upsert_playlist(iid, 'PL1', 'Mix', 1, 'h', 1.0)
    store.playlists.set_playlist_tracks(pl, [rid])

    app = create_app(store, lambda: {iid: SimpleNamespace()}, background_work=False)
    calls = {'catalog': 0}
    orig_catalog = local_music_mod.LocalMusic.catalog

    def spy_catalog(self):
        calls['catalog'] += 1
        return orig_catalog.fget(self)

    with TestClient(app, base_url='http://127.0.0.1') as client:
        monkeypatch.setattr(local_music_mod.LocalMusic, 'catalog', property(spy_catalog))
        assert client.get('/').status_code == 200
        assert calls['catalog'] == 0
        assert client.get(f'/track/recording/{recording_id}').status_code == 200
        assert calls['catalog'] == 0
        assert client.get('/library/local').status_code == 200
        assert calls['catalog'] == 1


def test_2657_unrelated_write_preserves_local_catalog_and_background_reader_succeeds(
    file_backed_store, tmp_path, monkeypatch
):
    store = file_backed_store
    audio = tmp_path / 'song.flac'
    audio.write_bytes(b'audio')
    row = {
        'root': str(tmp_path),
        'file': 'song.flac',
        'revision': local_music_mod.file_revision(audio.stat()),
        'title': 'Local Track',
        'artist': 'Local Artist',
        'duration': 210,
        'tagged': True,
    }
    store.tracks.publish_local_music(
        {'folders': {str(tmp_path): {'available': True, 'indexed': 1}},
         'files': {'local-1': row}},
        1,
    )
    work = SimpleNamespace(accepting=True, coordinator=SimpleNamespace(current=False))
    lm = local_music_mod.LocalMusic(store, work, lambda: False, now=lambda: 100.0)
    first_catalog = lm.catalog

    load_calls = 0
    orig_load = store.tracks.load_local_music

    def counting_load(now):
        nonlocal load_calls
        load_calls += 1
        return orig_load(now)

    monkeypatch.setattr(store.tracks, 'load_local_music', counting_load)

    store.settings.set_setting('unrelated_pref', 'value')
    second_catalog = lm.catalog
    assert second_catalog is first_catalog
    assert load_calls == 0

    acct = store.accounts.upsert_account('main', None, True)
    store.history.record_play_event(acct, '@local:song', None, 1000.0, source_timezone='UTC')
    third_catalog = lm.catalog
    assert third_catalog is first_catalog
    assert load_calls == 0

    def bg_read():
        with store.read_view() as reader:
            return reader.tracks.local_display_metadata()

    assert 'local-1' in _run_background(store, bg_read)


def test_2658_windowed_session_starts_bounded_listing_and_background_reads(file_backed_store):
    store = file_backed_store
    acct = store.accounts.upsert_account('main', None, True)
    p1 = store.playlists.upsert_playlist(acct, 'PL1', 'Alpha', 2, 'h1', 1.0)
    p2 = store.playlists.upsert_playlist(acct, 'PL2', 'Beta', 1, 'h2', 1.0)
    p_unplayed = store.playlists.upsert_playlist(acct, 'PL3', 'Gamma', 1, 'h3', 1.0)
    e1 = store.tracks.upsert_track('v1', 'Track One', 'Artist', None, 120, True, thumbnail='http://t/1.jpg')
    e2 = store.tracks.upsert_track('v2', 'Track Two', 'Artist', None, 120, True, thumbnail='http://t/2.jpg')
    e3 = store.tracks.upsert_track('v3', 'Track Three', 'Artist', None, 120, True)
    store.playlists.set_playlist_tracks(p1, [e1, e2])
    store.playlists.set_playlist_tracks(p2, [e2])
    store.playlists.set_playlist_tracks(p_unplayed, [e3])

    # Clear thumbnails on p1 to verify fallback_thumbs CTE picks first track by (position, entry_id).
    with store.conn:
        store.conn.execute("UPDATE playlists SET thumbnail='' WHERE id=?", (p1,))

    gap = 1800
    since = 10_000
    # Continuation across `since` (same playlist within gap): 9500 -> 10100 should NOT start at 10100.
    # Unlisted play between same playlist plays: 12000 (PL1) -> 12100 (None) -> 12200 (PL1) MUST split at 12200.
    events = [
        (5000, 'PL1', 'v1'),
        (7000, 'PL2', 'v2'),
        (9500, 'PL1', 'v1'),
        (10100, 'PL1', 'v2'),
        (12000, 'PL1', 'v1'),
        (12100, None, 'v2'),
        (12200, 'PL1', 'v3'),
    ]
    for at, pl_id, vid in events:
        store.history.record_play_event(acct, f'k-{at}', vid, at, playlist_ytm_id=pl_id, source_timezone='UTC')

    full = store.charts.playlist_session_starts(gap_seconds=gap)
    expected = [row for row in full if row[1] >= since]
    windowed = store.charts.playlist_session_starts(gap_seconds=gap, since=since)
    assert windowed == expected
    assert (p1, 10100) not in windowed
    assert (p1, 12200) in windowed

    stats1 = store.charts.get_playlist_playback_stats(gap_seconds=gap)
    listing_all = store.playlists.listing_rows(gap_seconds=gap)['rows']
    row_p1 = next(row for row in listing_all if row['id'] == p1)
    assert row_p1['thumbnail'] == 'http://t/1.jpg'
    assert (row_p1['last'], row_p1['listens']) == stats1[p1]

    # Bounded playlist_ids listing matches unbounded stats and handles playlists with no plays.
    bounded_p1 = store.playlists.listing_rows(gap_seconds=gap, playlist_ids=[p1])['rows']
    assert len(bounded_p1) == 1
    assert (bounded_p1[0]['last'], bounded_p1[0]['listens']) == stats1[p1]

    bounded_empty = store.playlists.listing_rows(gap_seconds=gap, playlist_ids=[p_unplayed])['rows']
    assert len(bounded_empty) == 1
    assert bounded_empty[0]['last'] is None and bounded_empty[0]['listens'] == 0

    def bg_charts():
        with store.read_view() as reader:
            bg_stats = reader.charts.get_playlist_playback_stats(gap_seconds=gap)
            bg_starts = reader.charts.playlist_session_starts(gap_seconds=gap)
            return bg_stats, bg_starts

    bg_stats, bg_starts = _run_background(store, bg_charts)
    assert bg_stats == stats1
    assert bg_starts == full


def test_2662_omnisearch_scope_null_titles_and_background_reader(file_backed_store):
    store = file_backed_store
    store.tracks.upsert_track('v_bey', 'Crazy in Love', 'Beyoncé', None, 200, True)
    store.tracks.upsert_track('v_apo', "Don't Stop Me Now", 'Queen', None, 200, True)
    store.tracks.upsert_track('v_null', None, 'Beyoncé', None, 195, True)
    # Non-library observed recording must remain excluded (#1363 Library scope).
    store.tracks.observe_track('disc_vid01', 'Beyoncé Discovery', 'Discovery Artist', album='Alb', duration_s=180)

    bey_hits = [row['vid'] for row in store.search.repository.song_matches('beyonce', limit=10)]
    assert set(bey_hits) == {'v_bey', 'v_null'}
    assert [row['vid'] for row in store.search.repository.song_matches('dont now', limit=10)] == ['v_apo']

    omni = store.search.omni_search('beyonce')
    omni_vids = [r['video_id'] for s in omni['sections'] if s['kind'] == 'songs' for r in s['rows']]
    assert set(omni_vids) == {'v_bey', 'v_null'}
    assert 'disc_vid01' not in omni_vids

    def bg_search():
        with store.read_view() as reader:
            return [row['vid'] for row in reader.search.repository.song_matches('beyonce', limit=10)]

    assert set(_run_background(store, bg_search)) == {'v_bey', 'v_null'}


def test_2662_track_history_template_omits_bridge_status_trigger():
    text = Path('src/yt_playlist/web/templates/_partials/track_history.html').read_text(encoding='utf-8')
    assert 'every 10s' in text
    assert 'X-History-Version' in text
    assert 'bridge-status from:window' not in text


def test_2662_embedding_chunk_cache_pinned_memo_and_background_reads(file_backed_store, monkeypatch):
    store = file_backed_store
    e1 = store.tracks.upsert_track('v1', 'Track One', 'Artist One', None, 180, True)
    key = store.tracks.catalog_subject(e1)['identity_key']
    vec = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
    store.rec_model.replace_rec_vectors([(key, vec.tobytes())])

    from yt_playlist.repos import embedding_files
    with embedding_files._CHUNK_CACHE_LOCK:
        embedding_files._CHUNK_CACHE.clear()

    fao_reads = 0
    orig_fao_read = fao.read

    def spy_fao_read(*args, **kwargs):
        nonlocal fao_reads
        fao_reads += 1
        return orig_fao_read(*args, **kwargs)

    monkeypatch.setattr(fao, 'read', spy_fao_read)

    with store.read_view() as reader:
        first = embedding_vectors.load_vectors(reader)
        assert first.keys == [key]
    assert fao_reads == 1

    # Unrelated write + repeated load reuse the decoded/verified chunk cache without hitting FAO on disk.
    store.settings.set_setting('unrelated_setting', 'changed')
    with store.read_view(pinned=True) as reader:
        memoized = reader.memoized_read(('collaborative-vectors',), lambda: embedding_vectors.load_vectors(reader))
        repeated = reader.memoized_read(('collaborative-vectors',), lambda: embedding_vectors.load_vectors(reader))
        assert memoized.keys == [key]
        assert repeated.keys == [key]
    assert fao_reads == 1

    def bg_vectors():
        with store.read_view() as reader:
            collab = embedding_vectors.load_vectors(reader)
            content = embedding_vectors.content_space(reader, include_new=False)
            return collab.keys, content.keys

    assert _run_background(store, bg_vectors) == ([key], [])
    assert fao_reads == 1
