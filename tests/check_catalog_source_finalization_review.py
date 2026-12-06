"""Recurring catalog-source repair retains independent progress across worker restart."""
import logging
from threading import Event, get_ident
from types import SimpleNamespace

import pytest

from tests.test_catalog_source_grooming import ARTIST, ATV, incomplete, youtube_video
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.rec import catalog_artist_grooming, catalog_source_grooming, catalog_work_grooming
from yt_playlist.rec.rec_worker import RecWorker


@pytest.fixture(autouse=True)
def single_source_turns(monkeypatch):
    """Step one source at a time to observe resume points between sources."""
    monkeypatch.setattr(catalog_source_grooming, 'TURN_SECONDS', 0)


@pytest.mark.parametrize('initial_connection', ['disconnected', 'unavailable-provider'])
def test_recurring_source_repair_preserves_later_credit_and_resumes_pending_source_after_restart(
        file_backed_store, monkeypatch, record_property, initial_connection):
    store = file_backed_store
    first = incomplete(store)
    later = store.tracks.upsert_track('later', 'Later song', 'Artist', 'Album', 200, True,
                                      album_browse_id='release-later')
    store.artists.observe(later, 'Artist', [{'name': 'Artist', 'id': ARTIST}], source='youtube', now=99)
    original_later = store.tracks.catalog_subject(later)
    connected, current = [False], [None]
    acquired, publications, turns = [], [], []
    # Isolate the source family while retaining the actual recurring dispatcher.
    monkeypatch.setattr(catalog_work_grooming, '_run_work_one', lambda *_args, **_kwargs: False)
    monkeypatch.setattr(catalog_artist_grooming, 'run_one', lambda *_args, **_kwargs: False)

    def phase(operation):
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                current[0].coordinator.current, get_ident())

    def watch(**kwargs):
        acquired.append(phase('watch:' + kwargs['videoId']))
        if not connected[0]:
            raise IntegrationUnavailable('youtube_music', 'unavailable', 1000)
        return {'tracks': [youtube_video(kwargs['videoId'])]}

    provider = SimpleNamespace(get_watch_playlist=watch)

    def clients():
        return {} if not connected[0] and initial_connection == 'disconnected' else {1: provider}

    def start(*, recovered=False):
        ctx = SimpleNamespace(store=store, client_provider=clients, now_fn=lambda: 103. if recovered else 100.,
                              logger=logging.getLogger(__name__))
        worker = RecWorker(ctx)
        work = worker.work
        current[0] = work
        finalize = work.coordinator.finalize

        def observed_finalize(target, *args, **kwargs):
            def publish(*values, **options):
                publications.append(phase(getattr(target, '__qualname__', type(target).__name__)))
                return target(*values, **options)
            return finalize(publish, *args, **kwargs)

        monkeypatch.setattr(work.coordinator, 'finalize', observed_finalize)
        actual_turn = worker._catalog_work_turn
        useful = Event()

        def turn():
            turns.append(phase('recurring-catalog-work'))
            result = actual_turn()
            repaired = store.tracks.catalog_source_subject(first['id'] if recovered else later)
            if repaired['video_type'] == ATV if recovered else repaired['artist_browse_id'] == ARTIST:
                useful.set()
            return result

        worker._periodic('catalog work', turn, 60, 0)
        return worker, work, useful

    def stop(worker, work):
        worker.shutdown()
        worker.join(5)
        work.close_admission()
        work.coordinator.shutdown()
        assert work.coordinator.join(5)

    worker, work, useful = start()
    try:
        assert useful.wait(15), 'The recurring dispatcher did not reach the later retained repair'
        assert work.wait(5)
    finally:
        stop(worker, work)
    initial = store.tracks._catalog_source_scan(False, False).cursor
    repaired_later = store.tracks.catalog_source_subject(later)
    record_property('initial_cursor', initial)
    record_property('initial_later_source', repaired_later)
    record_property('initial_first_source', store.tracks.catalog_source_subject(first['id']))
    assert repaired_later['artist_browse_id'] == ARTIST
    assert repaired_later['recording_id'] == original_later['recording_id']
    assert store.tracks.catalog_source_subject(first['id'])['video_type'] is None
    assert initial == 0
    calls_before_restart = list(acquired)
    connected[0] = True
    worker, work, useful = start(recovered=True)
    try:
        assert useful.wait(15), 'The pending provider source did not recover after worker restart'
        assert work.wait(5)
    finally:
        stop(worker, work)
    final = store.tracks.catalog_source_subject(first['id'])
    record_property('final_first_source', final)
    record_property('final_cursor', store.tracks._catalog_source_scan(False, False).cursor)
    record_property('provider_phases', acquired)
    record_property('publication_phases', publications)
    record_property('recurring_turns', turns)
    assert final['video_type'] == ATV and final['recording_id'] == first['recording_id']
    assert store.tracks.catalog_source_subject(later)['artist_browse_id'] == ARTIST
    assert [row[0] for row in acquired[len(calls_before_restart):]] == ['watch:original']
    assert all(row[1:3] == (1, True) for row in acquired + turns)
    assert publications and all(row[1:3] == (0, True) for row in publications)
    record_property('entry_point', 'RecWorker._periodic -> _catalog_work_turn -> actual source repair')
