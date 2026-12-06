"""Observe ordinary recurring enrichment after an external writer is released."""
from contextlib import closing
import json
import logging
import sqlite3
from threading import Event
import time
from types import SimpleNamespace

from yt_playlist.enrich.enrich_worker import EnrichWorker


def test_scheduled_enrichment_retries_saved_configuration_without_losing_music(
        file_backed_store, monkeypatch, record_property):
    store = file_backed_store
    source = store.tracks.upsert_track('contention-song', 'Saved song', 'Artist', duration_s=180)
    recording = store.tracks.recording_for_source('contention-song')
    original = {'deezer': {'fingerprint': 'review-original', 'status': 'available'}}
    changed = {'deezer': {'fingerprint': 'review-changed', 'status': 'available'}}
    store.enrichment_state.reconcile_provider_configuration(original)
    prepared, release, failed, succeeded = Event(), Event(), Event(), Event()
    report = {'scope': 'File-backed private library, real EnrichWorker ticker and SQL; controlled provider configuration/lookup'}
    worker = EnrichWorker(SimpleNamespace(store=store, now_fn=lambda: 1000.,
        logger=logging.getLogger(__name__)), waterfall_fn=lambda *args, **kwargs: None)
    calls = []

    def configuration(registry):
        calls.append(True)
        if len(calls) == 1:
            prepared.set()
            assert release.wait(10)
        return changed

    monkeypatch.setattr(worker.commands, 'configuration', configuration)
    monkeypatch.setattr(worker.commands, 'retry_artwork', lambda **kwargs: 0)
    drain = worker.drain_once

    def observe(*args, **kwargs):
        try:
            result = drain(*args, **kwargs)
        except sqlite3.OperationalError as error:
            report['first_exception'] = str(error)
            failed.set()
            raise
        else:
            report['successful_result'] = result
            succeeded.set()
            return result

    monkeypatch.setattr(worker, 'drain_once', observe)
    try:
        worker.start_ticker()
        assert prepared.wait(10)
        with closing(sqlite3.connect(store._db_path)) as blocker:
            blocker.execute('BEGIN IMMEDIATE')
            release.set()
            assert failed.wait(10), 'No contended ordinary turn observed'
            started = time.monotonic()
            with store.read_view() as reader:
                report['while_contended'] = dict(reader.conn.execute(
                    'SELECT fingerprint,status FROM enrichment_provider_config WHERE provider=?', ('deezer',)).fetchone())
            report['foreground_read_seconds'] = time.monotonic() - started
            assert report['while_contended'] == original['deezer']
            blocker.rollback()
        # The existing periodic registration retries; do not call reconciliation
        # directly or manually resubmit the failed callback.
        assert succeeded.wait(15), 'The ordinary recurring worker did not recover'
        report['saved_configuration'] = dict(store.conn.execute(
            'SELECT fingerprint,status FROM enrichment_provider_config WHERE provider=?', ('deezer',)).fetchone())
        report['jobs'] = store.enrichment_state.enrichment_provider_jobs(recording)
        report['saved_recording'] = store.tracks.recording_for_source('contention-song')
        assert report['saved_configuration'] == changed['deezer']
        assert report['saved_recording'] == recording
        assert len(calls) >= 2
        assert report['successful_result'] == 1
        assert not store.conn.in_transaction
    finally:
        release.set()
        worker.shutdown()
        worker.work.close_admission()
        worker.work.coordinator.shutdown()
        assert worker.work.coordinator.join(5)
        record_property('observed', json.dumps(report))
