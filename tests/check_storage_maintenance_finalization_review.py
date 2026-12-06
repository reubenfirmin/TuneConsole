"""Run real storage owners through RecWorker's periodic admission and dispatch."""
import logging
from threading import Event, get_ident
from types import SimpleNamespace

import pytest

from yt_playlist.core.playback_feedback import drain
from yt_playlist.core.worker_coordinator import BACKGROUND
from yt_playlist.rec import choice_evidence
from yt_playlist.rec.rec_worker import RecWorker


@pytest.mark.parametrize('family', ['evidence storage', 'retention'])
def test_scheduled_storage_owners_finish_without_readonly_writes_and_preserve_current_outputs(
        file_backed_store, monkeypatch, record_property, caplog, family):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    source = store.tracks.upsert_track('saved-song', 'Saved song', 'Artist', None, 200)
    playlist = store.playlists.upsert_playlist(account, 'Saved', 'Saved music', 1, '', 1)
    store.playlists.set_playlist_tracks(playlist, [source])
    choice_evidence.issue(store, 'radio', [{'id': 'quiet'}, {'id': 'loud'}], 900.,
                          context={}, opportunity_id='recent-offer')
    choice_evidence.respond(store, 'recent-offer', 'choice', 901., option_id='quiet', action_id='recent-choice')
    while store.playback_feedback.pending():
        assert drain(store)
    before = {kind: store.rec_ledger.evidence().get(kind, identity)
              for kind, identity in [('opportunity', 'recent-offer'), ('response', 'recent-choice')]}
    assert all(before.values())
    ctx = SimpleNamespace(store=store, client_provider=dict, now_fn=lambda: 1000.,
                          logger=logging.getLogger(__name__))
    worker = RecWorker(ctx)
    work, finished = worker.work, Event()
    periodic, advance, finalize = worker._periodic, worker._advance, work.coordinator.finalize
    turns, publications = [], []

    def phase(operation):
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                work.coordinator.current, get_ident())

    def selected_periodic(name, callback, interval, delay):
        if name == family:
            def periodic_turn():
                turns.append(phase('normal scheduled ' + name))
                result = callback()
                work.coordinator.cancel('rec: ' + name)
                return result
            periodic(name, periodic_turn, interval, delay)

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
        assert finished.wait(10), 'The real storage-maintenance dispatch did not finish'
        work.coordinator.call(lambda: None, priority=BACKGROUND)
        after = {kind: store.rec_ledger.evidence().get(kind, identity)
                 for kind, identity in [('opportunity', 'recent-offer'), ('response', 'recent-choice')]}
        progress = {name: {'result': state.result, 'pending': state.pending,
                           'failures': state.failures, 'error': state.error}
                    for name, state in worker.retention.progress.items()}
        maintenance = store.evidence_files.maintenance_state()
        record_property('entry_point', 'RecWorker.start_ticker -> actual ' + family + ' periodic turn -> PendingDispatch and real storage owners')
        record_property('maintenance_state', maintenance)
        record_property('evidence_recovery_failed', getattr(store, '_evidence_recovery_failed', False))
        record_property('retention_owner_progress', progress)
        record_property('saved_playlist_sources', store.playlists.get_playlist_track_ids(playlist))
        record_property('before_evidence', before)
        record_property('after_evidence', after)
        record_property('scheduled_turns', turns)
        record_property('publication_phases', publications)
        record_property('warning_log', caplog.text)
        assert store.playlists.get_playlist_track_ids(playlist) == [source]
        assert after == before
        assert turns and all(row[1:3] == (1, True) for row in turns)
        assert all(row[1:3] == (0, True) for row in publications)
        assert 'attempt to write a readonly database' not in caplog.text
        if family == 'evidence storage':
            assert not getattr(store, '_evidence_recovery_failed', False)
            assert maintenance['pending'] == 0 and maintenance['phase'] == 'inventory'
        else:
            assert progress
            assert all(state['error'] is None for state in progress.values())
    finally:
        worker.shutdown()
        worker.join(5)
        work.close_admission()
        work.coordinator.shutdown()
        assert work.coordinator.join(5)
