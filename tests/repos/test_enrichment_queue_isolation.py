"""Priority selection yields to serving work and admits only current recording jobs."""
from concurrent.futures import ThreadPoolExecutor
from tests.enrichment_support import complete_entries, seed_audio, seed_enrichment
from contextlib import contextmanager
import threading

import pytest


@pytest.fixture
def database(file_backed_store):
    store = file_backed_store
    store.enrichment_queue.save_caught_up_at(100)
    store.enrichment_state.reconcile_provider_configuration({
        "deezer": {"fingerprint": "original", "status": "available"}})
    for video, title in (("one", "First"), ("two", "Second")):
        store.tracks.upsert_track(video, title, "Artist", None, 200, created_at=1)
    return store


def test_queue_calculation_allows_foreground_reads_and_writes(database, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = database.read_snapshot

    @contextmanager
    def paused_reader():
        with original() as snapshot:
            assert snapshot.store.conn is not database.conn

            def progress():
                entered.set()
                assert release.wait(5), "Serving request was blocked by priority selection"
                return 0

            snapshot.store.conn.set_progress_handler(progress, 1)
            yield snapshot

    monkeypatch.setattr(database.enrichment_queue, "read_snapshot", paused_reader)
    with ThreadPoolExecutor(2) as pool:
        selection = pool.submit(database.enrichment_queue.next_enrich_batch, 2, providers=["deezer"], now=1000)
        try:
            assert entered.wait(5)

            def foreground():
                database.settings.set_setting("interactive", "saved")
                return database.settings.get_setting("interactive")

            assert pool.submit(foreground).result(2) == "saved"
        finally:
            release.set()
        assert [t["title"] for t in selection.result(5)] == ["First", "Second"]
    assert not database.conn.in_transaction


@pytest.mark.parametrize("change", [
    "completed", "retry", "cooldown", "removed", "input_changed", "pass_changed",
    "provider_disabled", "provider_reconfigured", "refresh_completed",
])
def test_snapshot_candidates_are_revalidated_before_job_admission(database, monkeypatch, change):
    first = dict(database.conn.execute("SELECT * FROM catalog_tracks WHERE video_id='one'").fetchone())
    if change == "refresh_completed":
        database.enrichment_queue.mark_recordings_enriched([first["recording_id"]], 10)
        database.enrichment_state.reconcile_provider_configuration({
            "deezer": {"fingerprint": "refresh", "status": "available"}})
    original = database.read_snapshot
    changed = False

    @contextmanager
    def changed_reader():
        nonlocal changed
        with original() as snapshot:
            yield snapshot
            if changed:
                return
            # One concurrent change, including when reconciliation opens its
            # own coverage snapshot while this injection is being applied.
            changed = True
            if change in ("completed", "pass_changed"):
                database.enrichment_queue.mark_recordings_enriched([first["recording_id"]], 1001)
                if change == "pass_changed":
                    # A new refresh belongs to a different pass, even with the same input.
                    with database.conn:
                        database.conn.execute("INSERT INTO enrichment_provider_state "
                                              "(recording_id,provider,cycle,at,status,failures,retry_at,error,queued) "
                                              "VALUES (?,'deezer',-1,0,'queued',0,0,'',1) "
                                              "ON CONFLICT(recording_id,provider) DO UPDATE SET queued=1",
                                              (first["recording_id"],))
            elif change in ("retry", "cooldown"):
                database.enrichment_state.record_enrichment_attempt(first["identity_key"], "deezer", {},
                    retry=True, now=1000)
                if change == 'cooldown':
                    database.enrichment_state.defer_integration('deezer', now=1000, retry_after=1030, error='new outage')
            elif change == "removed":
                with database.conn:
                    database.conn.execute("UPDATE track_sources SET library_origin=NULL,library_added_at=NULL WHERE id=?", (first["id"],))
            elif change == "input_changed":
                replacement = database.tracks.upsert_track("replacement", "First", "Artist", None, 200)
                assert replacement != first["id"]
                with database.conn:
                    database.conn.execute("UPDATE track_sources SET library_origin=NULL,library_added_at=NULL WHERE id=?", (first["id"],))
            elif change.startswith("provider_"):
                database.enrichment_state.reconcile_provider_configuration({"deezer": {
                    "fingerprint": "changed", "status": "disabled" if change == "provider_disabled" else "available"}})
            elif change == "refresh_completed":
                database.enrichment_state.record_enrichment_attempt(first["identity_key"], "deezer", {}, now=1000)

    monkeypatch.setattr(database.enrichment_queue, "read_snapshot", changed_reader)
    batch = database.enrichment_queue.next_enrich_batch(2, providers=["deezer"], now=1000)
    expected = [] if change in ("cooldown", "provider_disabled", "provider_reconfigured") else ["Second"]
    assert [t["title"] for t in batch] == expected
    assert not database.conn.in_transaction


def test_snapshot_reader_retains_its_own_pinned_queue(database):
    with database.read_snapshot() as snapshot:
        first = dict(database.conn.execute("SELECT * FROM catalog_tracks WHERE video_id='one'").fetchone())
        database.enrichment_queue.mark_recordings_enriched([first["recording_id"]], 1000)
        assert [t["title"] for t in snapshot.store.enrichment_queue.next_enrich_batch(2)] == ["First", "Second"]
    assert [t["title"] for t in database.enrichment_queue.next_enrich_batch(2)] == ["Second"]


@pytest.mark.parametrize('operation', ['coverage', 'remaining', 'stats', 'resweep', 'reconcile'])
def test_enrichment_scans_allow_foreground_reads_and_writes(database, monkeypatch, operation):
    complete_entries(database, [1, 2], 10)
    database.enrichment_state.record_enrichment_attempt('first|artist', 'musicbrainz', {}, now=10)
    entered, release = threading.Event(), threading.Event()
    boundary = 'read_snapshot' if operation == 'resweep' else 'read_view'
    original = getattr(database, boundary)

    @contextmanager
    def paused_reader(*args, **kwargs):
        with original(*args, **kwargs) as view:
            reader = view.store if boundary == 'read_snapshot' else view
            assert reader.conn is not database.conn
            if not entered.is_set():
                def progress():
                    entered.set()
                    assert release.wait(5), 'Serving request was blocked by an enrichment scan'
                    return 0

                reader.conn.set_progress_handler(progress, 1)
            try:
                yield view
            finally:
                reader.conn.set_progress_handler(None, 0)

    monkeypatch.setattr(database.enrichment_queue if operation == 'resweep' else database, boundary, paused_reader)
    operations = {
        'coverage': database.enrichment_reports.coverage_stats,
        'remaining': database.enrichment_reports.queue_remaining,
        'stats': database.enrichment_reports.queue_stats,
        'resweep': lambda: database.enrichment_queue.resweep_batch(2, 500, providers=['deezer'], now=1000),
        'reconcile': lambda: database.enrichment_state.reconcile_provider_configuration({
            'deezer': {'fingerprint': 'original', 'status': 'available'}}),
    }
    with ThreadPoolExecutor(2) as pool:
        work = pool.submit(operations[operation])
        try:
            assert entered.wait(5)

            def foreground():
                database.settings.set_setting('interactive', 'saved')
                return database.settings.get_setting('interactive')

            assert pool.submit(foreground).result(2) == 'saved'
        finally:
            release.set()
        work.result(5)
    assert not database.conn.in_transaction


@pytest.mark.parametrize('change', ['pass', 'retry', 'cooldown', 'removed', 'provider', 'pending', 'metadata'])
def test_resweep_rechecks_current_inputs_after_snapshot_selection(database, monkeypatch, change):
    complete_entries(database, [1, 2], 10)
    first = dict(database.conn.execute("SELECT * FROM catalog_tracks WHERE video_id='one'").fetchone())
    original = database.read_snapshot

    @contextmanager
    def changed_reader():
        with original() as snapshot:
            yield snapshot
        if change == 'pass':
            database.enrichment_queue.mark_recordings_enriched([first['recording_id']], 1001)
        elif change in ('retry', 'cooldown'):
            database.enrichment_state.record_enrichment_attempt(first['identity_key'], 'deezer', {},
                retry=True, now=1000)
            if change == 'cooldown':
                database.enrichment_state.defer_integration('deezer', now=1000, retry_after=1030, error='new outage')
        else:
            with database.conn:
                if change == 'removed':
                    database.conn.execute('UPDATE track_sources SET library_origin=NULL,library_added_at=NULL WHERE id=?', (first['id'],))
                elif change == 'provider':
                    database.conn.execute("UPDATE enrichment_provider_config SET fingerprint='changed' WHERE provider='deezer'")
                elif change == 'pending':
                    database.conn.execute("INSERT INTO enrichment_provider_state "
                                          "(recording_id,provider,cycle,at,status,failures,retry_at,error,queued) "
                                          "VALUES (?,'deezer',-1,0,'queued',0,0,'',1) "
                                          "ON CONFLICT(recording_id,provider) DO UPDATE SET queued=1",
                                          (first['recording_id'],))
                elif change == 'metadata':
                    seed_enrichment(database, first['id'], 'House', '2000')
                    seed_audio(database, first['id'], bpm=120, danceability=.5)

    monkeypatch.setattr(database.enrichment_queue, 'read_snapshot', changed_reader)
    result = database.enrichment_queue.resweep_batch(2, 500, providers=['deezer'], now=1000)
    # Completed metadata and audio do not close a missing graph connection.
    expected = [] if change in ('cooldown', 'provider') else (
        ['First', 'Second'] if change == 'metadata' else ['Second'])
    assert [t['title'] for t in result] == expected
