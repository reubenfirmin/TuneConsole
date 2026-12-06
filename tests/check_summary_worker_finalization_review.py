"""Inspect real default projection turns and their saved results after reopening."""
from datetime import datetime, timezone
import logging
from threading import Event, get_ident
from types import SimpleNamespace

import pytest

from tests.conftest import seed_catalog_track
from yt_playlist.core.store import Store
from yt_playlist.core.worker_coordinator import BACKGROUND
from yt_playlist.rec import taste_analysis
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.repos import metadata_writes


def timestamp(day):
    return datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp()


def scheduled_summaries(store, monkeypatch, now, *, timeout=10):
    ctx = SimpleNamespace(store=store, client_provider=dict, now_fn=lambda: now,
                          logger=logging.getLogger(__name__))
    worker = RecWorker(ctx)
    work, finished = worker.work, Event()
    periodic, advance, finalize = worker._periodic, worker._advance, work.coordinator.finalize
    turns, publications = [], []

    def phase(operation):
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                work.coordinator.current, get_ident())

    def selected_periodic(name, callback, interval, delay):
        if name == 'projections':
            def turn():
                turns.append(phase('normal default projections poll'))
                result = callback()
                work.coordinator.cancel('rec: ' + name)
                return result
            periodic(name, turn, interval, delay)

    def observed_advance():
        turns.append(phase('normal pending dispatch'))
        result = advance()
        if result is None:
            finished.set()
        return result

    def observed_finalize(callback, *args, **kwargs):
        def publish(*values, **options):
            publications.append(phase(getattr(callback, '__qualname__', type(callback).__name__)))
            return callback(*values, **options)
        return finalize(publish, *args, **kwargs)

    monkeypatch.setattr(worker, '_periodic', selected_periodic)
    monkeypatch.setattr(worker, '_advance', observed_advance)
    monkeypatch.setattr(work.coordinator, 'finalize', observed_finalize)
    monkeypatch.setattr(worker, '_poll_tv', lambda: False)
    try:
        worker.start_ticker()
        assert finished.wait(timeout), 'The normal summary dispatch did not finish'
        work.coordinator.call(lambda: None, priority=BACKGROUND)
        return {
            'library_taste': store.rec_proposals.library_taste_summary(),
            'library_consumer': taste_analysis.library_summary(store),
            'trends': store.rec_proposals.get_proposals('trend_rollups'),
            'cleanup': store.rec_proposals.get_proposals('cleanup'),
            'analytics': store.listening_analytics.prepared(),
            'edition': store.listening_analytics.prepared('listening_edition'),
            'failures': dict(worker.projections.failures),
            'completed': dict(worker.projections.completed),
            'first_play': store.trends.first_play_map('track'),
            'turns': turns, 'publications': publications,
        }
    finally:
        worker.shutdown()
        worker.join(5)
        work.close_admission()
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


@pytest.mark.parametrize('surface', ['library_taste', 'analytics', 'trends', 'cleanup'])
def test_normal_projection_outputs_publish_and_incorporate_history_after_reopen(
        file_backed_store, monkeypatch, record_property, caplog, surface):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    source = seed_catalog_track(store, 'saved-song', 'Saved song', 'Artist',
                                video_id='saved-video', genre='Techno')
    catalog_only = store.tracks.upsert_track('catalog-only', 'Catalog only', 'Other artist',
                                            None, 200, library=False)
    with store.conn:
        metadata_writes.select(store.conn, catalog_only, 'genre', 'Jazz', 'fixture')
    assert not store.tracks.song_library_membership('catalog-only')['owned']
    saved = store.playlists.upsert_playlist(account, 'saved', 'Saved music', 1, '', 1)
    store.playlists.set_playlist_tracks(saved, [source])
    store.playlists.upsert_playlist(account, 'empty', 'Empty playlist', 0, '', 1)
    for day in ('2026-08-10', '2026-09-10', '2026-10-10'):
        store.history.record_history_plays(account, timestamp(day), ['saved-song'], source_timezone='UTC')
    now = timestamp('2026-10-10')

    first = scheduled_summaries(store, monkeypatch, now)
    record_property('entry_point', 'RecWorker.start_ticker -> default projections periodic poll -> PendingDispatch -> real summary owners')
    record_property('selected_surface', surface)
    record_property('first_outputs_and_phases', first)
    record_property('first_warning_log', caplog.text)
    assert first[surface] is not None, f'{surface} published no saved result: {first["failures"]}'
    assert first['failures'].get(surface) == 0

    path = store._db_path
    store.conn.close()
    reopened = Store(path)
    try:
        reopened.init_schema()
        reopened.history.record_history_plays(account, timestamp('2026-09-11'),
                                               ['saved-song'], source_timezone='UTC')
        reopened.playlists.upsert_playlist(account, 'second-empty', 'Another empty playlist', 0, '', now)
        second = scheduled_summaries(reopened, monkeypatch, now)
        record_property('reopened_outputs_and_phases', second)
        record_property('warning_log', caplog.text)
        assert second[surface] is not None
        assert second['failures'].get(surface) == 0
        assert reopened.playlists.get_playlist_track_ids(saved) == [source]
        assert not reopened.tracks.song_library_membership('catalog-only')['owned']
        assert second['first_play'] == first['first_play']
        assert second['first_play']['saved-song'] == int(timestamp('2026-08-10') // 86400)
        for result in (first, second):
            assert result['turns'] and all(row[1:3] == (1, True) for row in result['turns'])
            assert all(row[1:3] == (0, True) for row in result['publications'])
        if surface == 'library_taste':
            assert first['library_consumer']['genre_plays'] == {'Techno': 4}
            assert second['library_consumer']['genre_plays'] == {'Techno': 5}
        elif surface == 'trends':
            for result, plays in ((first, 1), (second, 2)):
                story = result['trends']['story']
                assert story['month'] == '2026-09'
                numbers = next(beat for beat in story['beats'] if beat['kind'] == 'numbers')
                assert (numbers['plays'], numbers['listen_days']) == (plays, plays)
        elif surface == 'cleanup':
            # The ordinary saved one-song playlist is also a tiny-playlist
            # finding. Adding one empty playlist adds one finding, not two.
            assert first['cleanup']['count'] == 2
            assert second['cleanup']['count'] == 3
        else:
            assert first['analytics']['built_at'] == second['analytics']['built_at'] == now
            assert first['edition'] is not None and second['edition'] is not None
    finally:
        reopened.conn.close()
