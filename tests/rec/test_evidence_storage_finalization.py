"""Maintenance publishes short SQL prefixes without retaining file locks."""
from contextlib import closing, contextmanager
from threading import Event, local

import pytest

from yt_playlist.core.activity import Activity, WorkBudgetExceeded
from yt_playlist.core.evidence_inventory import Inventory
from yt_playlist.core.evidence_ledger import EvidenceLedger
from yt_playlist.core.evidence_paths import maintenance_path
from yt_playlist.core.evidence_retirement import Retirements, BATCH
from yt_playlist.composition.store import Store
from yt_playlist.rec import choice_evidence
from yt_playlist.repos.evidence_files import EvidenceFileRepo


@contextmanager
def workers(store):
    work = Activity()
    work.coordinator.writer = store
    try:
        yield work
    finally:
        work.close_admission()
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def saved_evidence(store, *, expired=0):
    account = store.accounts.upsert_account('Main', None, True)
    source = store.tracks.upsert_track('saved-song', 'Saved song', 'Artist', None, 200)
    playlist = store.playlists.upsert_playlist(account, 'Saved', 'Saved music', 1, '', 1)
    store.playlists.set_playlist_tracks(playlist, [source])
    ledger = store.rec_ledger.evidence()
    context = ledger.artifact({'at': 1})
    for identity in ['kept', *(f'expired-{index:03}' for index in range(expired))]:
        ledger.put('opportunity', identity, {'schema': 1, 'id': identity, 'format': 'radio',
            'at': 1, 'observed_at': 1, 'episode_id': identity,
            'context': context, 'options': [{'id': 'quiet'}]})
    ledger.put('response', 'chosen', {'schema': 1, 'id': 'chosen', 'opportunity_id': 'kept',
        'kind': 'choice', 'option_id': 'quiet', 'at': 2, 'observed_at': 2})
    # Exercise collection of old files directly; checkpointing is independently
    # exercised by the ordinary scheduled maintenance and progressive tests.
    store.evidence_files.update_maintenance(phase='retention')
    return ledger, source, playlist


def assert_saved(store, source, playlist, expected):
    ledger = store.rec_ledger.evidence()
    assert {kind: ledger.get(kind, identity) for kind, identity in (
        ('opportunity', 'kept'), ('response', 'chosen'))} == expected
    assert store.playlists.get_playlist_track_ids(playlist) == [source]


def test_file_scan_allows_foreground_write_and_finalizers_release_file_locks(
        file_backed_store, monkeypatch):
    store = file_backed_store
    ledger, source, playlist = saved_evidence(store, expired=40)
    expected = {kind: ledger.get(kind, identity) for kind, identity in (
        ('opportunity', 'kept'), ('response', 'chosen'))}
    recording = store.tracks.recording_for_source('saved-song')
    entered, release, depth = Event(), Event(), local()
    budget, scan = EvidenceLedger._budget, Inventory.scan

    @contextmanager
    def observed_budget(files):
        with budget(files) as state:
            depth.value = getattr(depth, 'value', 0) + 1
            try:
                yield state
            finally:
                depth.value -= 1

    def held_scan(inventory, **kwargs):
        if not entered.is_set():
            assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
            entered.set()
            assert release.wait(10)
        return scan(inventory, **kwargs)

    monkeypatch.setattr(EvidenceLedger, '_budget', observed_budget)
    monkeypatch.setattr(Inventory, 'scan', held_scan)
    with workers(store) as work:
        finalize, publications = work.coordinator.finalize, []

        def publish(callback, *args, **kwargs):
            assert not getattr(depth, 'value', 0), 'Waiting for SQL while retaining the file-capacity lock'
            assert not store.choice_capture._capture_lock._is_owned()
            publications.append(callback.__qualname__)
            return finalize(callback, *args, **kwargs)

        monkeypatch.setattr(work.coordinator, 'finalize', publish)
        maintenance = work.start_worker(choice_evidence.maintain_storage,
            args=(store, 10**9), worker='evidence_storage')
        try:
            assert entered.wait(5)
            def like():
                with store.tracks.repository.rating_transaction():
                    store.tracks.repository.rate_recording(recording, 'LIKE', 10**9)
            work.submit(like).result(5)
            assert store.tracks.recording_rating_status(recording) == 'LIKE'
            assert not maintenance.done()
        finally:
            release.set()
        assert not maintenance.result(10)['deferred']
        assert 'EvidenceFileRepo.retire_files' in publications
        assert 'AlbumFeedback._protect_retention' in publications
    assert not store.evidence_files.maintenance_state()['pending']
    assert_saved(store, source, playlist, expected)
    assert {row['id'] for row in ledger.records('opportunity')} == {'kept'}


@pytest.mark.parametrize('boundary', ['before-sql', 'after-sql'])
def test_deleted_file_receipts_resume_only_unacknowledged_batches_after_restart(
        file_backed_store, monkeypatch, boundary):
    store = file_backed_store
    ledger, source, playlist = saved_evidence(store, expired=70)
    expected = {kind: ledger.get(kind, identity) for kind, identity in (
        ('opportunity', 'kept'), ('response', 'chosen'))}
    path = maintenance_path(ledger.directory, 1, 'retirements')
    retire, attempted = EvidenceFileRepo.retire_files, []

    def interrupted(repository, identities):
        attempted.append(set(identities))
        assert len(identities) <= BATCH
        assert not store.choice_capture._capture_lock._is_owned()
        if len(attempted) == 2 and boundary == 'before-sql':
            raise WorkBudgetExceeded('Retirement SQL has not committed')
        result = retire(repository, identities)
        if len(attempted) == 2 and boundary == 'after-sql':
            raise WorkBudgetExceeded('Retirement SQL committed; acknowledgement has not been saved')
        return result

    monkeypatch.setattr(EvidenceFileRepo, 'retire_files', interrupted)
    with workers(store) as work:
        result = work.start_worker(choice_evidence.maintain_storage,
            args=(store, 10**9), worker='evidence_storage').result(10)
    assert result['deferred']
    assert len(attempted) == 2 and len(attempted[0]) == BATCH
    remaining = Retirements(ledger.directory, path=path)
    assert remaining.files.isdisjoint(attempted[0])
    assert attempted[1] <= remaining.files
    assert store.evidence_files.maintenance_state()['pending']
    assert_saved(store, source, playlist, expected)

    with closing((reopened := Store(store._db_path)).conn):
        reopened._bind_repositories()
        with workers(reopened) as work:
            result = work.start_worker(choice_evidence.maintain_storage,
                args=(reopened, 10**9), worker='evidence_storage').result(10)
        assert not result['deferred']
        assert all(batch.isdisjoint(attempted[0]) for batch in attempted[2:])
        assert not Retirements(ledger.directory, path=path).files
        assert not reopened.evidence_files.maintenance_state()['pending']
        assert_saved(reopened, source, playlist, expected)
        assert {row['id'] for row in reopened.rec_ledger.evidence().records('opportunity')} == {'kept'}


def test_maintenance_ignores_non_choice_inbox_backlog_and_bounds_yield_checks(
        file_backed_store, monkeypatch):
    import os
    from pathlib import Path
    from yt_playlist.controllers.recommendation_jobs import PendingCommands
    from yt_playlist.core import fao

    store = file_backed_store
    ledger, source, playlist = saved_evidence(store, expired=150)
    expected = {kind: ledger.get(kind, identity) for kind, identity in (
        ('opportunity', 'kept'), ('response', 'chosen'))}
    account = store.accounts.upsert_account('Main', None, True)
    queue = store.playback_feedback.queue
    for index in range(40):
        kind = ('player', 'duration', 'live', 'action', 'served')[index % 5]
        queue.capture(kind, account, {'videoId': 'saved-song'}, float(index))

    commands = PendingCommands(store, lambda: 10**9, None, None,
        retention=None, prepare=None, full_due=None, rebuild=None,
        bundles=None, projection=None, poll_tv=None, groups=None)

    inbox_reads, inbox_listings = [], []
    original_read, original_listdir = fao.read, os.listdir

    def observed_read(path, *args, **kwargs):
        if Path(path).parent == queue.file.records:
            inbox_reads.append(Path(path).name)
        return original_read(path, *args, **kwargs)

    def observed_listdir(path, *args, **kwargs):
        if Path(path) == queue.file.records:
            inbox_listings.append(path)
        return original_listdir(path, *args, **kwargs)

    monkeypatch.setattr(fao, 'read', observed_read)
    monkeypatch.setattr(os, 'listdir', observed_listdir)
    with workers(store) as work:
        result = work.start_worker(choice_evidence.maintain_storage,
            args=(store, 10**9), kwargs={'should_yield': commands.observations_pending},
            worker='evidence_storage').result(15)
        assert not result['deferred']
        assert inbox_reads == []
        assert 1 <= len(inbox_listings) <= 20, len(inbox_listings)
        assert_saved(store, source, playlist, expected)
        assert {row['id'] for row in ledger.records('opportunity')} == {'kept'}

        inbox_reads.clear()
        inbox_listings.clear()
        queue.capture('choice_offer', None, {'data': {
            'record': {'id': 'queued-offer'}, 'context': {}}}, 10**9)
        store.evidence_files.update_maintenance(phase='retention')
        deferred = work.start_worker(choice_evidence.maintain_storage,
            args=(store, 10**9), kwargs={'should_yield': commands.observations_pending},
            worker='evidence_storage').result(15)
        assert deferred['deferred']
        assert all('-choice_offer-' in name for name in inbox_reads), inbox_reads
        assert len(inbox_listings) <= 4, len(inbox_listings)

