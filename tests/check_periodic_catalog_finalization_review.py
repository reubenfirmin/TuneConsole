"""Check the real catalog and mix-selection periodic registrations across reopen."""
import logging
from threading import Event, get_ident
from types import SimpleNamespace

from tests.test_catalog_song_versions import grouped, official
from yt_playlist.core.store import Store
from yt_playlist.core.worker_coordinator import BACKGROUND
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.repos import catalog_grooming, metadata_writes, recording_selection, worker_settings


def periodic_once(store, monkeypatch, family):
    ctx = SimpleNamespace(store=store, client_provider=dict, now_fn=lambda: 1000.,
                          logger=logging.getLogger(__name__))
    worker = RecWorker(ctx)
    work, finished = worker.work, Event()
    periodic, finalize = worker._periodic, work.coordinator.finalize
    turns, publications, errors = [], [], []

    def phase(operation):
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                work.coordinator.current, get_ident())

    def selected_periodic(name, callback, interval, delay):
        if name == family:
            def turn():
                turns.append(phase('normal scheduled ' + name))
                try:
                    return callback()
                except Exception as error:
                    errors.append((type(error).__name__, str(error)))
                    raise
                finally:
                    work.coordinator.cancel('rec: ' + name)
                    finished.set()
            periodic(name, turn, interval, delay)

    def observed_finalize(callback, *args, **kwargs):
        def publish(*values, **options):
            publications.append(phase(getattr(callback, '__qualname__', type(callback).__name__)))
            return callback(*values, **options)
        return finalize(publish, *args, **kwargs)

    monkeypatch.setattr(worker, '_periodic', selected_periodic)
    monkeypatch.setattr(work.coordinator, 'finalize', observed_finalize)
    try:
        worker.start_ticker()
        assert finished.wait(10), 'The selected real periodic turn did not finish'
        work.coordinator.call(lambda: None, priority=BACKGROUND)
        return {'turns': turns, 'publications': publications, 'errors': errors,
                'mix_selection_prepared': worker._mix_selection_prepared}
    finally:
        worker.shutdown()
        worker.join(5)
        work.close_admission()
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def assert_phases(result):
    assert not result['errors'], result['errors']
    assert result['turns'] and all(row[1:3] == (1, True) for row in result['turns'])
    assert result['publications'] and all(row[1:3] == (0, True) for row in result['publications'])


def test_normal_catalog_grooming_retains_partial_progress_and_served_relationships_after_reopen(
        file_backed_store, monkeypatch, record_property):
    store = file_backed_store
    pair = [official(store, 'mixed', 'Song (Mixed)'), official(store, 'original', 'Song')]
    other = official(store, 'other-performer', 'Song (Live)', artist_id='different-performer')
    unknown = official(store, 'unknown-performer', 'Song (Radio Edit)', artist_id=None)
    identities = [row['recording_id'] for row in [*pair, other, unknown]]
    monkeypatch.setattr(catalog_grooming, 'BATCH_SIZE', 2)
    first = periodic_once(store, monkeypatch, 'catalog grooming')
    initial = catalog_grooming._state(store.conn)
    record_property('first_periodic_phases', first)
    record_property('first_cursor', initial)
    assert_phases(first)
    assert initial['version_cursor'] == pair[-1]['recording_id']
    assert initial['song_versions_done'] is False
    assert grouped(store, *pair)
    assert not grouped(store, pair[0], other)
    assert not grouped(store, pair[0], unknown)

    path = store._db_path
    store.conn.close()
    reopened = Store(path)
    try:
        reopened.init_schema()
        assert catalog_grooming._state(reopened.conn) == initial
        second = periodic_once(reopened, monkeypatch, 'catalog grooming')
        continued = catalog_grooming._state(reopened.conn)
        third = periodic_once(reopened, monkeypatch, 'catalog grooming')
        completed = catalog_grooming._state(reopened.conn)
        decisions = {'supported_pair': grouped(reopened, *pair),
                     'different_performer': grouped(reopened, pair[0], other),
                     'missing_credit': grouped(reopened, pair[0], unknown)}
        labels = [tuple(row) for row in reopened.conn.execute(
            'SELECT video_id,mix_context FROM track_sources ORDER BY id')]
        record_property('entry_point', 'RecWorker.start_ticker -> actual catalog grooming periodic registration -> _poll_catalog_groom -> real controller/repository -> saved policy and VersionSelection')
        record_property('reopened_periodic_phases', [second, third])
        record_property('continued_cursor', continued)
        record_property('completed_cursor', completed)
        record_property('served_grouping_decisions', decisions)
        record_property('saved_source_labels', labels)
        for result in (second, third):
            assert_phases(result)
        assert continued['version_cursor'] == unknown['recording_id']
        assert completed['song_versions_done'] is True and completed['next_at'] > 1000.
        assert decisions == {'supported_pair': True, 'different_performer': False, 'missing_credit': False}
        assert labels == [('mixed', 'mixed'), ('original', None),
                          ('other-performer', None), ('unknown-performer', None)]
        assert [row[0] for row in reopened.conn.execute(
            'SELECT id FROM recordings WHERE redirect_recording_id IS NULL ORDER BY id')] == identities
    finally:
        reopened.conn.close()


def test_normal_mix_selection_fills_existing_facts_and_remains_ready_after_reopen(
        file_backed_store, monkeypatch, record_property):
    store = file_backed_store
    available = store.tracks.upsert_track('available', 'Available', 'Artist', 'Exact album', 210, True)
    unavailable = store.tracks.upsert_track('unavailable', 'Unavailable', 'Artist', 'Other album', 180, False)
    with store.conn.atomic():
        metadata_writes.select(store.conn, available, 'mb_year', '2001', 'fixture')
        metadata_writes.select(store.conn, unavailable, 'mb_year', '1998', 'fixture')
        # Controlled cold preparation state: source facts exist, while this
        # one-time derived cache and its receipt have not been filled yet.
        store.conn.execute('UPDATE recordings SET effective_album=NULL,effective_duration_s=NULL,'
                           'effective_mb_year=NULL,has_playable_source=0')
        worker_settings.save(store.conn, recording_selection.READY, '0')

    def facts(database):
        return [tuple(row) for row in database.conn.execute(
            'SELECT title,effective_album,effective_duration_s,effective_mb_year,has_playable_source '
            'FROM recordings ORDER BY id')]

    before = facts(store)
    first = periodic_once(store, monkeypatch, 'mix selection')
    prepared = facts(store)
    record_property('controlled_cold_facts', before)
    record_property('first_periodic_phases', first)
    record_property('prepared_facts', prepared)
    assert_phases(first)
    assert first['mix_selection_prepared'] is True
    assert recording_selection.ready(store.conn)
    assert prepared == [('Available', 'Exact album', 210, '2001', 1),
                        ('Unavailable', None, None, None, 0)]

    path = store._db_path
    store.conn.close()
    reopened = Store(path)
    try:
        reopened.init_schema()
        second = periodic_once(reopened, monkeypatch, 'mix selection')
        record_property('entry_point', 'RecWorker.start_ticker -> actual mix selection periodic registration -> _poll_mix_selection -> recording_selection.prepare')
        record_property('reopened_periodic_phases', second)
        record_property('reopened_facts', facts(reopened))
        assert_phases(second)
        assert second['mix_selection_prepared'] is True
        assert recording_selection.ready(reopened.conn)
        assert facts(reopened) == prepared
    finally:
        reopened.conn.close()
