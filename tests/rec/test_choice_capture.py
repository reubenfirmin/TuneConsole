"""Listening capture must leave serving responsive and preserve the actual offered state."""
from tests.file_content_support import age_file
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import threading
from types import SimpleNamespace

import pytest

from yt_playlist.core.activity import Activity
from yt_playlist.composition.playback_feedback import drain
from yt_playlist.core import fao
from yt_playlist.core.evidence_ledger import EvidenceLedger
from yt_playlist.composition.choice_composition import playback
from yt_playlist.rec import choice_evidence as choices
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.rec.worker_queue import Job


@pytest.fixture
def capture(file_backed_store, monkeypatch):
    store = file_backed_store
    worker = RecWorker(SimpleNamespace(store=store, work=Activity(),
        logger=logging.getLogger(__name__), now_fn=lambda: 100), enabled=False)
    worker.work.coordinator.writer = store
    try:
        yield store, worker
    finally:
        worker.shutdown()
        worker.work.coordinator.shutdown()
        assert worker.work.coordinator.join(5)


def flush(store, worker):
    return worker.work.command(drain, store, limit=128)


def test_capture_freezes_menu_and_observations_before_worker_writes(capture, monkeypatch):
    store, worker = capture
    calls = []
    put = EvidenceLedger.put

    def observed_put(ledger, *args, **kwargs):
        calls.append(threading.get_ident())
        return put(ledger, *args, **kwargs)

    monkeypatch.setattr(EvidenceLedger, 'put', observed_put)
    options = [{'id': 'a', 'score': .9}, {'id': 'b', 'score': .8}]
    context = {'at': 90, 'layers': {'now': {'events': 2}}}
    oid = choices.present(store, 'albums', options, 100, context=context, window=1)
    assert choices.present(store, 'albums', options, 101, context=context, window=1) == oid
    assert choices.respond(store, oid, 'visible', 102, visible=['a', 'b'])
    details = {'source': ['album']}
    assert choices.respond(store, oid, 'choice', 103, option_id='a', details=details)
    assert not calls
    assert store.playback_feedback.pending() == 3
    assert choices.opportunity(store, oid)['at'] == 100
    # Confirmed playback can bind to a menu while its raw write is still queued.
    iid = store.accounts.upsert_account('main', None, True)
    playback(store).bind(iid, 'PL', 'v1', oid, 'a', 104)
    assert playback(store).observe(iid, 'PL', 'v1', 'ended', 180, 180, 1, 105)
    assert not calls
    options[0]['score'] = 999
    context['layers']['now']['events'] = 999
    details['source'].append('changed')
    # The coordinator already dispatches this command to its writer and waits for completion.
    flush(store, worker)
    assert calls and all(ident != threading.get_ident() for ident in calls)
    assert not store.playback_feedback.pending()
    offer = choices.opportunity(store, oid)
    assert offer['options'][0]['score'] == .9
    assert choices.resolve_context(store, {'artifact': offer['context']})['layers']['now']['events'] == 2
    ledger = store.rec_ledger.evidence()
    responses = ledger.records('response')
    assert {row['kind'] for row in responses} == {'visible', 'choice', 'experience'}
    choice = next(row for row in responses if row['kind'] == 'choice')
    assert choice['at'] == 103 and choice['details'] == {'source': ['album']}
    # A rerender after persistence also retains the first observation time.
    choices.present(store, 'albums', offer['options'], 110,
                    context={'at': 90, 'layers': {'now': {'events': 2}}}, window=1)
    flush(store, worker)
    assert choices.opportunity(store, oid)['at'] == 100


def test_delayed_responses_keep_the_offer_active_when_each_was_seen(capture):
    store, worker = capture
    first = choices.issue(store, 'radio', [{'id': 'seed-a'}], 100,
                          context={'layers': {'now': {'events': 1}}}, episode_id='episode-a')
    assert choices.respond(store, first, 'visible', 101, option_id='seed-a')
    assert choices.respond(store, first, 'choice', 102, option_id='seed-a')
    second = choices.issue(store, 'radio', [{'id': 'seed-b'}], 103,
                           context={'layers': {'now': {'events': 2}}}, episode_id='episode-b')
    assert choices.respond(store, second, 'visible', 104, option_id='seed-b')
    assert choices.respond(store, second, 'choice', 105, option_id='seed-b')

    flush(store, worker)

    offers = {row['id']: row for row in store.rec_ledger.evidence().records('opportunity')}
    responses = store.rec_ledger.evidence().records('response')
    assert offers[first]['episode_id'] == 'episode-a'
    assert offers[second]['episode_id'] == 'episode-b'
    assert [(row['opportunity_id'], row['kind'], row['option_id'], row['at']) for row in responses] == [
        (first, 'visible', 'seed-a', 101), (first, 'choice', 'seed-a', 102),
        (second, 'visible', 'seed-b', 104), (second, 'choice', 'seed-b', 105),
    ]


def test_invalid_capture_does_not_drop_later_events(capture, caplog):
    store, worker = capture
    oid = choices.issue(store, 'mixes', [{'id': 'a'}], 100, context={})
    with pytest.raises(ValueError, match='Response precedes'):
        choices.respond(store, oid, 'choice', 99, option_id='a')
    with pytest.raises(ValueError, match='Response does not belong'):
        choices.respond(store, oid, 'choice', 101, option_id='wrong')
    assert choices.respond(store, oid, 'choice', 102, option_id='a')
    flush(store, worker)
    events = store.rec_ledger.evidence().records('response')
    assert [(event['at'], event['option_id']) for event in events] == [(102, 'a')]


def test_close_resolves_the_held_offer_before_its_worker_write(capture):
    store, worker = capture
    first = choices.present(store, 'albums', [{'id': 'a'}], 100, context={}, window=1)
    second = choices.present(store, 'albums', [{'id': 'b'}], 101, context={}, window=2)
    assert not store.rec_ledger.evidence().records('opportunity')
    assert choices.close_window(store, 'albums', 102, opportunity_id=first)['id'] == first
    choices.close_window(store, 'albums', 103, opportunity_id=first)
    flush(store, worker)
    responses = store.rec_ledger.evidence().records('response')
    assert [(row['opportunity_id'], row['kind']) for row in responses] == [(first, 'close')]
    assert choices.opportunity(store, second)


def test_shutdown_retains_the_durable_backlog_instead_of_dropping_evidence(capture):
    store, worker = capture
    oid = choices.issue(store, 'albums', [{'id': 'a'}], 100, context={})
    for index in range(63):
        assert choices.respond(store, oid, 'open', 101, option_id='a', action_id=str(index))
    assert choices.respond(store, oid, 'choice', 102, option_id='a')
    second = choices.present(store, 'albums', [{'id': 'b'}], 103, context={}, window=2)
    assert second
    assert store.rec_proposals.get_proposals('choice_window:albums') is None
    worker.shutdown()
    assert store.choice_capture.get(oid) is not None
    assert not store.rec_ledger.evidence().records('opportunity')
    assert flush(store, worker) == 66
    assert not store.playback_feedback.pending()
    assert len(store.rec_ledger.evidence().records('response')) == 64
    assert choices.opportunity(store, second)


def test_pending_offer_protects_its_context_during_retention(capture):
    store, worker = capture
    reference = choices.freeze_context(store, {'at': 50, 'layers': {'saved': {'version': 1}}})
    oid = choices.issue(store, 'albums', [{'id': 'a'}], 100, context=reference)
    choices.maintain_storage(store, 10 ** 12)
    assert store.rec_ledger.evidence().get('artifact', reference['artifact'])
    flush(store, worker)
    offer = choices.opportunity(store, oid)
    assert choices.resolve_context(store, {'artifact': offer['context']})['at'] == 50
    assert not store.choice_capture.artifacts()


def test_queued_response_protects_its_old_opportunity_until_worker_writes(capture):
    store, worker = capture
    oid = choices.issue(store, 'albums', [{'id': 'a'}], 100, context={'old': True})
    flush(store, worker)
    choices.respond(store, oid, 'choice', 101, option_id='a')
    assert oid in store.choice_capture.opportunities()
    choices.maintain_storage(store, 10**12)
    assert choices.opportunity(store, oid)
    flush(store, worker)
    assert store.rec_ledger.evidence().records('response')[0]['kind'] == 'choice'
    assert not store.choice_capture.opportunities()


def test_worker_recovers_capacity_once_before_releasing_capture(capture, monkeypatch):
    from yt_playlist.core.evidence_ledger import EvidenceBudgetExceeded
    store, worker = capture
    oid = choices.issue(store, 'albums', [{'id': 'a'}], 100, context={})
    original = EvidenceLedger.put
    attempts, maintenance = [], []

    def initially_full(ledger, kind, *args, **kwargs):
        if kind == 'opportunity':
            attempts.append(kind)
            if len(attempts) == 1:
                raise EvidenceBudgetExceeded('full')
        return original(ledger, kind, *args, **kwargs)

    monkeypatch.setattr(EvidenceLedger, 'put', initially_full)
    monkeypatch.setattr(choices, 'maintain_storage', lambda *args, **kwargs: maintenance.append(kwargs))
    flush(store, worker)
    assert len(attempts) == 2 and maintenance == [{'required_bytes': 0}]
    assert choices.opportunity(store, oid)
    assert not store.choice_capture.opportunities()


def test_storage_pressure_preserves_capture_context_and_responses_until_due_retry(capture, monkeypatch):
    store, worker = capture
    ledger = store.rec_ledger.evidence()
    reference = choices.freeze_context(store, {'at': 50, 'layers': {'saved': {'version': 1}}})
    for path in ledger.directory.glob('artifact/*/*.json'):
        age_file(path, mtime_ns=1000000000)
    monkeypatch.setattr(store.rec_ledger, 'evidence', lambda: ledger)
    worker.ctx.now_fn = lambda: 10_000
    ledger.byte_budget = sum(fao.read(path).info.logical_bytes for path in ledger.directory.glob('*/*/*.json')) + 1
    oid = choices.issue(store, 'albums', [{'id': 'a'}], 100, context=reference)
    assert choices.respond(store, oid, 'choice', 101, option_id='a')
    from yt_playlist.core.worker_coordinator import Again
    from yt_playlist.web.context import Ctx
    captures = list(store.choice_capture.file.rows())
    assert worker.work.command(Ctx._apply_observations, worker.ctx) == Again(5)
    assert list(store.choice_capture.file.rows()) == captures
    assert ledger.get('opportunity', oid) is None
    assert store.choice_capture.get(oid)['at'] == 100
    assert reference['artifact'] in store.choice_capture.artifacts()
    assert ledger.get('artifact', reference['artifact'])
    assert choices.respond(store, oid, 'open', 102, option_id='a')
    # Backoff returns ownership to the coordinator; a user command can finish
    # without waiting for storage to recover or starting recommendation work.
    worker.work.command(store.settings.set_setting, 'interactive', 'saved')
    assert store.settings.get_setting('interactive') == 'saved'
    assert ledger.get('opportunity', oid) is None
    ledger.byte_budget = 100_000
    flush(store, worker)
    assert not store.playback_feedback.pending()
    assert not store.choice_capture.opportunities() and not store.choice_capture.artifacts()
    assert ledger.get('opportunity', oid)['at'] == 100
    assert choices.resolve_context(store, {'artifact': ledger.get('opportunity', oid)['context']})['at'] == 50
    assert sorted((row['kind'], row['at']) for row in ledger.records('response')) == [
        ('choice', 101), ('open', 102)]


def test_worker_reclaims_acknowledged_diagnostics_for_the_actual_failed_allocation(capture, monkeypatch):
    from yt_playlist.core.choice_checkpoints import checkpoint
    store, worker = capture
    groups = [{'mode_id': 1, 'label': 'Group 1', 'families': [['Jazz', 2]], 'centroid': [1.0, 0.0], 'size': 2, 'rep_keys': ['a', 'b']},
              {'mode_id': 2, 'label': 'Group 2', 'families': [['House', 2]], 'centroid': [0.0, 1.0], 'size': 2, 'rep_keys': ['a', 'b']}]
    ledger = store.rec_ledger.evidence()
    monkeypatch.setattr(store.rec_ledger, 'evidence', lambda: ledger)
    worker.ctx.now_fn = lambda: 2000
    old = choices.issue(store, 'albums', [{'id': 'a', 'score': 1},
                                       {'id': 'b', 'mode_id': 2, 'score': 0}], 100,
                        context={'at': 100, 'groups': groups, 'layers': {'saved': 'x' * 20_000}})
    choices.respond(store, old, 'choice', 101, option_id='a')
    flush(store, worker)
    original = ledger.get('opportunity', old)
    original_responses = ledger.records('response')
    for path in ledger.directory.glob('artifact/*/*.json'):
        age_file(path, mtime_ns=1000000000)
    choices.maintain_storage(store, 2000)
    learned = checkpoint(ledger, original['context'])
    assert learned and ledger.get('artifact', original['context'])
    # Controlled protected byte pressure keeps this diagnostic graph below the
    # ten-percent ceiling, while leaving too little space for a new publication.
    ledger.put('forecast', 'capacity-fixture', {'padding': 'p' * 400_000})
    used = sum(fao.read(path).info.logical_bytes for path in ledger.files.paths())
    ledger.byte_budget = used + 1
    ordinary = choices.maintain_storage(store, 2000)
    assert ordinary['optional_context_bytes'] > 0 and not ordinary['full']
    assert ledger.get('artifact', original['context'])
    new = choices.issue(store, 'mixes', [{'id': 'c'}], 2000,
                        context={'at': 2000, 'groups': groups, 'layers': {'saved': 'new'}})
    choices.respond(store, new, 'choice', 2001, option_id='c')
    flush(store, worker)
    assert not store.playback_feedback.pending()
    assert ledger.get('opportunity', new)
    assert any(row['opportunity_id'] == new for row in ledger.records('response'))
    assert ledger.get('opportunity', old) == original
    for response in original_responses:
        assert ledger.get('response', response['id']) == response
    assert checkpoint(ledger, original['context']) == learned
    assert ledger.get('artifact', original['context']) is None


@pytest.mark.parametrize('shared_components', [False, True], ids=['manifest', 'shared-components'])
def test_preparation_reclaims_capacity_and_keeps_original_inputs(capture, monkeypatch, shared_components):
    from yt_playlist.core.choice_checkpoints import checkpoint

    store, worker = capture
    groups = [{'mode_id': 1, 'label': 'Group 1', 'families': [['Jazz', 2]], 'centroid': [1.0, 0.0], 'size': 2, 'rep_keys': ['a', 'b']},
              {'mode_id': 2, 'label': 'Group 2', 'families': [['House', 2]], 'centroid': [0.0, 1.0], 'size': 2, 'rep_keys': ['a', 'b']}]
    ledger = store.rec_ledger.evidence()
    monkeypatch.setattr(store.rec_ledger, 'evidence', lambda: ledger)
    originals = []
    for index in range(3):
        identity = choices.issue(store, 'albums', [{'id': 'a', 'score': 1}],
            100 + index, context={'at': 100 + index, 'groups': groups,
                                  'layers': {'saved': str(index) * 80_000}})
        assert choices.respond(store, identity, 'choice', 110 + index, option_id='a')
        originals.append(identity)
    flush(store, worker)
    for path in ledger.directory.glob('artifact/*/*.json'):
        age_file(path, mtime_ns=1000000000)
    choices.maintain_storage(store, 2000)
    offers = [ledger.get('opportunity', identity) for identity in originals]
    learned = {offer['context']: checkpoint(ledger, offer['context']) for offer in offers}
    assert all(learned.values())
    responses = ledger.records('response')
    ledger.put('forecast', 'preparation-capacity-fixture', {'padding': 'p' * 4_000_000})
    ledger.byte_budget = sum(fao.read(path).info.logical_bytes for path in ledger.files.paths()) + 1
    ordinary = choices.maintain_storage(store, 2000)
    assert ordinary['optional_context_bytes'] > 200_000
    context = {'at': 2000, 'groups': groups, 'layers': {'saved': 'new preparation' * 100}}
    if shared_components:
        # Reuse an old component, then allocate two new components. Each may
        # need recovery; reclaiming its original owner must not erase the reuse.
        context['layers'] = {'shared': '0' * 80_000, 'first': 'a' * 70_000, 'second': 'b' * 70_000}
    reference = choices.freeze_context(store, context)
    assert choices.resolve_context(store, reference) == context
    for offer in offers:
        assert ledger.get('opportunity', offer['id']) == offer
        assert checkpoint(ledger, offer['context']) == learned[offer['context']]
    assert ledger.records('response') == responses
    used = sum(fao.read(path).info.logical_bytes for path in ledger.files.paths())
    assert int((ledger.directory / '.budget').read_text()) == used <= ledger.byte_budget


def test_failed_preparation_is_not_memoized_as_a_success(capture, monkeypatch):
    from yt_playlist.core.evidence_ledger import EvidenceBudgetExceeded

    store, worker = capture
    ledger = store.rec_ledger.evidence()
    ledger.byte_budget = 1
    context = {'at': 100, 'layers': {'saved': 'the original inputs'}}
    with store.read_snapshot() as snapshot:
        reader = snapshot.store
        monkeypatch.setattr(reader.rec_ledger, 'evidence', lambda: ledger)
        monkeypatch.setattr(store.rec_ledger, 'evidence', lambda: ledger)
        with pytest.raises(EvidenceBudgetExceeded):
            reader.memoized_read('preparation-capacity-regression', lambda: choices.freeze_context(reader, context))
    assert store.rec_proposals.get_proposals('album_prepared') is None
    ledger.byte_budget = 10_000
    with store.read_snapshot() as snapshot:
        reference = snapshot.store.memoized_read('preparation-capacity-regression',
            lambda: choices.freeze_context(snapshot.store, context))
    assert choices.resolve_context(store, reference) == context
    assert not store.playback_feedback.pending()


@pytest.mark.parametrize('phase', ['before-maintenance', 'after-ledger-inventory'])
def test_ledger_retention_preserves_response_admitted_after_protection_inventory(capture, monkeypatch, phase):
    from yt_playlist.core.evidence_inventory import Inventory
    from yt_playlist.rec import rec_params

    store, worker = capture
    ledger = store.rec_ledger.evidence()
    monkeypatch.setattr(store.rec_ledger, 'evidence', lambda: ledger)
    now = 100 + (rec_params.get_param(store, 'choice_retention_d') + 1) * 86400
    offer = choices.issue(store, 'albums', [{'id': 'a'}], 100, context={'at': 100, 'groups': []})
    flush(store, worker)
    original = ledger.get('opportunity', offer)
    context = choices.resolve_context(store, {'artifact': original['context']})
    assert context['at'] == 100
    assert not store.choice_capture.opportunities() and not store.playback_feedback.pending()
    for path in ledger.directory.glob('artifact/*/*.json'):
        age_file(path, mtime_ns=1000000000)
    boundaries = []
    scan = Inventory.scan

    def admit():
        assert ledger.get('opportunity', offer) == original
        assert choices.respond(store, offer, 'choice', now, option_id='a', action_id='late-response')
        assert offer in store.choice_capture.opportunities()
        assert store.playback_feedback.pending() == 1
        assert ledger.get('response', 'late-response') is None
        boundaries.append('admission')

    def after_inventory(inventory, **kwargs):
        assert inventory.ledger.directory == ledger.directory
        assert inventory.ledger.references == ledger.repository.references()
        rows = scan(inventory, **kwargs)
        assert not any(path.parts[-3] == 'response' for path in rows)
        boundaries.append('inventory')
        if phase == 'after-ledger-inventory' and boundaries == ['inventory']:
            admit()
        return rows

    monkeypatch.setattr(Inventory, 'scan', after_inventory)
    if phase == 'before-maintenance':
        admit()
    # The second inventory refresh includes publications completed while the
    # collector released its file lock to admit durable feedback protection.
    result = ledger.maintain(now - rec_params.get_param(store, 'choice_retention_d') * 86400,
                            protected_opportunities=(), pending_protection=store.choice_capture.protection)
    assert boundaries == (['admission', 'inventory', 'inventory'] if phase == 'before-maintenance'
                          else ['inventory', 'admission', 'inventory'])
    assert ledger.get('opportunity', offer) == original
    assert choices.resolve_context(store, {'artifact': original['context']}) == context
    assert result['retired_unanswered'] == 0
    flush(store, worker)
    assert ledger.get('response', 'late-response')['opportunity_id'] == offer
    assert not store.choice_capture.opportunities() and not store.playback_feedback.pending()


def test_scheduled_retention_yields_to_an_arriving_choice(capture, monkeypatch):
    from yt_playlist.core import evidence_inventory
    from yt_playlist.core.evidence_inventory import Inventory

    store, worker = capture
    ledger = store.rec_ledger.evidence()
    offer = choices.issue(store, 'albums', [{'id': 'a'}], 90, context={'at': 90})
    flush(store, worker)
    store.evidence_files.update_maintenance(phase='retention')
    entry = Inventory._entry_for_identity
    admitted = False

    def admit_during_scan(inventory, *args):
        nonlocal admitted
        if not admitted:
            admitted = True
            assert choices.respond(store, offer, 'choice', 95, option_id='a', action_id='during-retention')
            assert ledger.get('response', 'during-retention') is None
        return entry(inventory, *args)

    monkeypatch.setattr(evidence_inventory, 'YIELD_CHECK_EVERY', 1)
    monkeypatch.setattr(Inventory, '_entry_for_identity', admit_during_scan)
    worker.jobs.merge(Job.EVIDENCE_STORAGE)
    worker.work.command(lambda: list(worker._run_pending()))
    flush(store, worker)

    assert admitted
    assert ledger.get('response', 'during-retention')['opportunity_id'] == offer
    assert store.evidence_files.maintenance_state()['pending']
    assert store._evidence_progress['files_saved'] > 0
    assert store._evidence_progress['files_checked'] < store._evidence_progress['files_total']
    choices.maintain_storage(store, 100)
    assert store._evidence_progress['files_checked'] == store._evidence_progress['files_total']


def test_retained_mix_start_waits_for_queued_offer(capture):
    from yt_playlist.composition import playback_feedback

    store, worker = capture
    account = store.accounts.upsert_account('Main', None, True)
    source = store.tracks.upsert_track('mix-song', 'Mix song', 'Artist', available=True)
    playlist = store.playlists.upsert_playlist(account, 'PL-generated', 'Generated mix', 1, 'h', 1)
    store.playlists.set_playlist_tracks(playlist, [source])
    offer = choices.issue(store, 'mixes', [{'id': 'comfort', 'tracks': []}], 90,
                          context={'at': 90}, opportunity_id='waiting-mix')
    store.playlist_recipes.set_recipe('PL-generated', {'opportunity_id': offer, 'option_id': 'comfort'}, now=91)
    playback_feedback.capture(store, 'live', account, {
        'videoId': 'mix-song', 'title': 'Mix song', 'artist': 'Artist', 'videoVerified': True,
        'metadataVerified': True, 'playlist': 'PL-generated'}, 92)

    assert store.playback_feedback.pending() == 2
    # Offer and playback share one ordered journal, so one normal projection
    # turn can publish the offer before attributing its first play.
    assert flush(store, worker) == 2
    assert not store.playback_feedback.pending()
    assert store.rec_ledger.evidence().get('response', f'mix:{playlist}:start')['opportunity_id'] == offer


def test_snapshot_maintenance_uses_live_owner_pins(capture, monkeypatch):
    from yt_playlist.rec import rec_params

    store, worker = capture
    ledger = store.rec_ledger.evidence()
    monkeypatch.setattr(store.rec_ledger, 'evidence', lambda: ledger)
    offer = choices.issue(store, 'albums', [{'id': 'a'}], 100, context={'at': 100, 'groups': []})
    flush(store, worker)
    now = 100 + (rec_params.get_param(store, 'choice_retention_d') + 1) * 86400
    with store.read_snapshot() as snapshot:
        assert choices.respond(store, offer, 'choice', now, option_id='a', action_id='snapshot-pending')
        choices.maintain_storage(snapshot.store, now)
    assert ledger.get('opportunity', offer)
    flush(store, worker)
    assert ledger.get('response', 'snapshot-pending')


def test_response_after_committed_retirement_is_rejected(capture, monkeypatch):
    from yt_playlist.rec import rec_params

    store, worker = capture
    ledger = store.rec_ledger.evidence()
    monkeypatch.setattr(store.rec_ledger, 'evidence', lambda: ledger)
    offer = choices.issue(store, 'albums', [{'id': 'a'}], 100, context={'at': 100, 'groups': []})
    flush(store, worker)
    now = 100 + (rec_params.get_param(store, 'choice_retention_d') + 1) * 86400
    choices.maintain_storage(store, now)
    assert ledger.get('opportunity', offer) is None
    assert choices.respond(store, offer, 'choice', now, option_id='a') is False
    assert not store.choice_capture.opportunities() and not store.playback_feedback.pending()


def test_capacity_cleanup_failure_keeps_capture_across_shutdown(capture, monkeypatch):
    store, worker = capture
    ledger = store.rec_ledger.evidence()
    ledger.byte_budget = 1
    monkeypatch.setattr(store.rec_ledger, 'evidence', lambda: ledger)
    def unavailable(*args, **kwargs):
        raise OSError('maintenance unavailable')
    monkeypatch.setattr(choices, 'maintain_storage', unavailable)
    oid = choices.issue(store, 'mixes', [{'id': 'a'}], 100, context={})
    with pytest.raises(OSError, match='maintenance unavailable'):
        flush(store, worker)
    assert store.playback_feedback.pending() == 1
    assert store.choice_capture.get(oid) is not None
    worker.shutdown()
    assert store.playback_feedback.pending() == 1
    assert store.choice_capture.get(oid) is not None


@pytest.mark.parametrize('format', ['radio', 'mixes'])
def test_slow_durable_write_does_not_hold_serving_connection(capture, monkeypatch, format):
    store, worker = capture
    entered, release = threading.Event(), threading.Event()
    put = EvidenceLedger.put

    def slow_put(ledger, *args, **kwargs):
        entered.set()
        assert release.wait(5)
        return put(ledger, *args, **kwargs)

    monkeypatch.setattr(EvidenceLedger, 'put', slow_put)
    oid = choices.issue(store, format, [{'id': 'seed'}], 100, context={})
    with ThreadPoolExecutor(2) as threads:
        future = threads.submit(flush, store, worker)
        try:
            assert entered.wait(2)
            threads.submit(store.settings.set_setting, 'interactive', 'saved').result(1)
            assert choices.opportunity(store, oid)['options'][0]['id'] == 'seed'
            assert not future.done()
        finally:
            release.set()
        future.result(5)
