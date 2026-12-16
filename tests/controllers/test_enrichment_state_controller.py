"""Provider retry and refresh decisions use mocked persistence."""
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import call, create_autospec

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.controllers.enrichment_state import EnrichmentState, RECONCILE_BATCH
from yt_playlist.controllers.enrichment import Enrichment
from yt_playlist.controllers.metadata_choices import MetadataChoices
from yt_playlist.core.activity import WorkBudgetExceeded
from yt_playlist.repos.metadata_runtime_files import RuntimeMetadataFiles
from yt_playlist.repos.metadata_observations import MetadataObservation, SubjectChanged
from yt_playlist.core.metadata_contract import Capture
from yt_playlist.core.evidence_ledger import canonical
from yt_playlist.core import native_metadata_policy as native
from yt_playlist.repos.enrichment_state import EnrichmentStateRepo

pytestmark = pytest.mark.usefixtures('no_database')


@pytest.fixture
def state():
    repo = create_autospec(EnrichmentStateRepo, instance=True, spec_set=True)
    writing = False

    @contextmanager
    def transaction():
        nonlocal writing
        assert not writing
        writing = True
        try:
            yield
        finally:
            writing = False

    repo.state_transaction.side_effect = transaction
    repo.reserve_file.return_value = 257
    repo.integration_cooldown.return_value = None
    repo.artwork_state.return_value = None
    repo.configuration_inputs.return_value = {'runtime': True, 'configuration': {}, 'frontiers': {}}
    repo.provider_refresh_pending.return_value = False
    repo.missing_provider_coverage.return_value = []
    repo.missing_provider_coverages.side_effect = lambda providers, **kwargs: {name: [] for name in providers}
    files = create_autospec(RuntimeMetadataFiles, instance=True, spec_set=True)
    files.retained.side_effect = nullcontext
    @contextmanager
    def write_reserved(records):
        assert not writing, 'Publish files after committing their reservations'
        yield
        assert not writing, 'Release file leases after the head transaction'

    files.write_reserved.side_effect = write_reserved
    def read(*args, **kwargs):
        assert not writing, 'Read detached file references before taking the SQL writer'
        return files.read.return_value
    files.read.side_effect = read
    files.delete_reserved.return_value = 0
    repo.retire_file_revisions.return_value = []
    state = EnrichmentState(repo, create_autospec(MetadataChoices, instance=True, spec_set=True), files,
                            create_autospec(Enrichment, instance=True, spec_set=True), lambda: ['a', 'b'])
    return state


@pytest.mark.parametrize(('previous', 'retry_after', 'failures', 'deadline'), [
    (None, 0, 1, 130), (None, 200, 1, 200),
    ({'failures': 1, 'retry_at': 0}, 0, 2, 160),
    ({'failures': 10, 'retry_at': 0}, 0, 11, 3700),
    ({'failures': 1, 'retry_at': 10000}, 0, 2, 10000),
])
def test_integration_outage_backoff_is_bounded_and_preserves_later_deadlines(state, previous, retry_after, failures, deadline):
    state.repository.integration_cooldown.return_value = previous
    result = state.defer_integration('a', now=100, retry_after=retry_after, error='outage')
    assert result == {'provider': 'a', 'failures': failures, 'retry_at': deadline, 'error': 'outage'}
    state.repository.store_integration_cooldown.assert_called_once_with(result)


@pytest.mark.parametrize(('previous', 'status', 'retry_in', 'failures', 'deadline'), [
    (None, 'retry', 0, 1, 160), ({'failures': 1}, 'retry', 0, 2, 220),
    ({'failures': None}, 'retry', 0, 1, 160),
    ({'failures': 10}, 'retry', 0, 11, 1000), (None, 'retry', 2000, 1, 2100),
    ({'failures': 10}, 'found', 0, 0, 0), ({'failures': 10}, 'no_match', 0, 0, 0),
])
def test_artwork_backoff_is_separate_and_success_clears_failure_count(state, previous, status, retry_in, failures, deadline):
    state.repository.artwork_state.return_value = previous
    outcome = SimpleNamespace(status=status, retry_in=retry_in, error='detail')
    state.record_artwork_result(7, ['release'], outcome, 100)
    state.repository.store_artwork_result.assert_called_once_with(7, ['release'],
        dict(status=status, failures=failures, retry_at=deadline, error='detail'))


def test_coverage_uses_status_facts_without_loading_provider_documents(state):
    state.repository.coverage_inputs.return_value = [
        dict(provider='disabled', configured='disabled', status='found', pending=True),
        dict(provider='unavailable', configured='missing_key', status='retry', pending=False),
        dict(provider='found', configured='available', status='found', pending=True),
        dict(provider='retry', configured='available', status='retry', pending=True),
        dict(provider='pending', configured='available', status=None, pending=True),
        dict(provider='unknown', configured='available', status=None, pending=False)]
    assert state.provider_coverage(2) == {'disabled': 'disabled', 'unavailable': 'missing_key',
        'found': 'found', 'retry': 'retry', 'pending': 'pending', 'unknown': 'unknown'}
    state.repository.provider_state_inputs.assert_not_called()
    state.repository.state_transaction.assert_not_called()


def test_provider_state_reads_retained_files_after_sql_without_a_reporting_transaction(state, monkeypatch):
    monkeypatch.setattr('yt_playlist.controllers.enrichment_state.clock', lambda now: 1000)
    events = []

    @contextmanager
    def retained():
        events.append('retain')
        yield
        events.append('release')

    state.files.retained.side_effect = retained
    inputs = {'runtime': True, 'subject': {'entry_id': 7, 'recording_id': 8, 'video_id': 'video'},
        'rows': [{'provider_id': 3, 'state': {'recording_id': 8, 'provider': 'a', 'at': 900, 'status': 'found'}}]}
    state.repository.provider_state_inputs.side_effect = lambda *args, **kwargs: events.append('sql') or inputs
    state.files.read.side_effect = lambda *args, **kwargs: events.append('read') or {
        'recording_id': 8, 'entry_id': 99, 'input_video_id': 'other', 'fields': {'bpm': 120, 'year': '2000'}}
    assert state.enrichment_provider_state(8, entry_id=7)['a']['fields'] == {'bpm': 120}
    assert events == ['retain', 'sql', 'read', 'release']
    state.files.read.assert_called_once_with('alternatives', (8, 3), 900., missing=True)
    state.repository.state_transaction.assert_not_called()


@pytest.mark.parametrize('provider_id', [None, 3])
def test_old_answer_remains_available_when_provider_is_identified(state, monkeypatch, provider_id):
    monkeypatch.setattr('yt_playlist.controllers.enrichment_state.clock', lambda now: 7 * 86400 + 1)
    state.repository.provider_state_inputs.return_value = {'runtime': True, 'subject': None,
        'rows': [{'provider_id': provider_id, 'state': {'recording_id': 8, 'provider': 'a', 'at': 0, 'status': 'found'}}]}
    state.files.read.return_value = {'fields': {'genre': 'Jazz'}}
    assert state.enrichment_provider_state(8)['a']['fields'] == ({'genre': 'Jazz'} if provider_id else {})
    assert state.enrichment_provider_state(8)['a']['status'] == 'found'
    if provider_id is None:
        state.files.read.assert_not_called()
    else:
        state.files.read.assert_called_with('alternatives', (8, 3), 0., missing=True)


def test_attempt_video_filter_uses_the_captured_input_without_reading_it_twice(state, monkeypatch):
    monkeypatch.setattr('yt_playlist.controllers.enrichment_state.clock', lambda now: 1000)
    state.repository.attempt_inputs.return_value = {'runtime': True, 'subject': None,
        'rows': [{'provider_id': 3, 'state': {'recording_id': 8, 'provider': 'a', 'at': 900, 'status': 'found'}}]}
    state.files.read.return_value = {'recording_id': 8, 'input_video_id': 'other', 'fields': {'bpm': 120}}
    assert state.enrichment_attempts('key', 'video') == {}
    state.files.read.assert_called_once()


@pytest.fixture
def attempt_state(state):
    state.repository.attempt_context.return_value = {
        'layout': 'runtime', 'subject': {'entry_id': 7, 'recording_id': 8, 'video_id': 'video'},
        'recording_id': 8, 'cycle': 10, 'previous': None, 'provider_id': 3, 'attempt': None}
    state.repository.capture_inputs.return_value = {**state.repository.attempt_context.return_value['subject'],
        'layout': 'runtime', 'attempts': False}
    state.repository.completion_inputs.return_value = {'states': {'rows': []}}
    return state


@pytest.mark.parametrize(('previous_cycle', 'previous_failures', 'retry_after', 'failures', 'deadline'), [
    (10, 0, 0, 1, 130), (10, 1, 0, 2, 160), (10, 20, 0, 21, 3700),
    (9, 20, 0, 1, 130), (10, 0, 200, 1, 200),
])
def test_attempt_backoff_resets_by_cycle_caps_delay_and_honors_provider_deadline(
        attempt_state, previous_cycle, previous_failures, retry_after, failures, deadline):
    state = attempt_state
    state.repository.attempt_context.return_value['previous'] = {
        'at': 50, 'cycle': previous_cycle, 'failures': previous_failures}
    state.files.read.return_value = {'fields': {}}
    state.record_enrichment_attempt('key', 'a', {'genre': 'Jazz'}, retry=True, now=100,
        retry_after=retry_after, error='offline', run_id='run')
    result = state.repository.store_attempt.call_args.args[3]
    assert (result['failures'], result['retry_at'], result['status']) == (failures, deadline, 'retry')
    document = state.files.write_reserved.call_args.args[0][0]['data']
    assert document['error'] == 'offline'
    assert 'expires_at' not in document
    state.repository.completion_inputs.assert_not_called()


@pytest.mark.parametrize(('completed_at', 'captured_at', 'previous_run', 'run', 'now'), [
    (50, 40, 'old', 'new', 100), (50, 60, 'same', 'same', 100), (100, 200, 'old', 'new', 100),
])
def test_older_or_replayed_runtime_attempt_cannot_write_state_or_finish_a_newer_job(
        attempt_state, completed_at, captured_at, previous_run, run, now):
    state = attempt_state
    state.repository.attempt_context.return_value['previous'] = {'at': completed_at, 'cycle': 10, 'failures': 0}
    state.files.read.return_value = {'run_id': previous_run, 'fields': {}}
    captured = Capture(7, 8, 'video', 'a', canonical({'genre': 'Jazz'}), run, captured_at)
    state.record_enrichment_attempt('key', 'a', captured.fields, run_id=run, delivery_id=captured, now=now)
    state.files.write_reserved.assert_not_called()
    state.repository.store_attempt.assert_not_called()
    state.repository.completion_inputs.assert_not_called()


def test_completion_requires_the_whole_captured_result(attempt_state):
    state = attempt_state
    captured = Capture(7, 8, 'video', 'a', canonical({'genre': 'Jazz', 'bpm': 120}), 'run', 10)
    with pytest.raises(ValueError, match='whole captured result'):
        state.record_enrichment_attempt('key', 'a', {'genre': 'Jazz'}, delivery_id=captured, run_id='run', now=20)
    state.files.write_reserved.assert_not_called()
    state.repository.store_attempt.assert_not_called()


def test_attempt_file_failure_cannot_advance_completion_or_clear_refresh_work(attempt_state):
    state = attempt_state
    state.files.write_reserved.side_effect = OSError('full')
    with pytest.raises(OSError, match='full'):
        state.record_enrichment_attempt('key', 'a', {'genre': 'Jazz'}, now=100)
    state.repository.store_attempt.assert_not_called()
    state.repository.finish_provider_job.assert_not_called()
    state.enrichment.refresh_genre.assert_not_called()


def test_attempt_changed_during_file_publication_keeps_the_newer_state(attempt_state):
    state = attempt_state
    original = state.repository.attempt_context.return_value
    state.repository.attempt_context.side_effect = [original, original, {**original, 'cycle': 11}]
    with pytest.raises(SubjectChanged, match='changed during file publication'):
        state.record_enrichment_attempt('key', 'a', {'genre': 'Jazz'}, now=100)
    state.files.write_reserved.assert_called_once()
    state.repository.store_attempt.assert_not_called()
    state.repository.finish_provider_job.assert_not_called()


@pytest.mark.parametrize(('prior_entry', 'cycle', 'expected'), [
    (7, 10, {'year': '1999', 'bpm': 120}),
    (99, 10, {'bpm': 120}), (7, 9, {'bpm': 120}),
])
def test_attempt_retains_only_same_cycle_fields_with_proven_item_scope(attempt_state, prior_entry, cycle, expected):
    state = attempt_state
    state.repository.attempt_context.return_value['previous'] = {'at': 50, 'cycle': cycle, 'failures': 1}
    state.files.read.return_value = {'entry_id': prior_entry, 'recording_id': 8, 'input_video_id': 'video',
        'fields': {'genre': 'Jazz', 'year': '1999'}}
    state.record_enrichment_attempt('key', 'a', {'bpm': 120}, now=100)
    assert state.files.write_reserved.call_args.args[0][0]['data']['fields'] == expected


def test_genre_refresh_and_configuration_reads_follow_the_committed_attempt(attempt_state):
    state, events = attempt_state, []

    @contextmanager
    def transaction():
        events.append('begin attempt')
        yield
        events.append('commit attempt')

    state.repository.state_transaction.side_effect = transaction
    state.repository.completion_inputs.return_value = {'states': {'subject': None, 'rows': [
        {'provider_id': 3, 'state': {'recording_id': 8, 'provider': 'b', 'at': 90,
                                    'status': 'found'}, 'file': None}]}}
    state.files.read.return_value = {'fields': {'genre': 'Jazz'}}
    state.provider_order = lambda: events.append('read configuration') or ['a', 'b']
    state.repository.store_attempt.side_effect = lambda *args, **kwargs: events.append('store attempt')
    state.enrichment.refresh_genre.side_effect = lambda *args, **kwargs: events.append('select genre')
    state.repository.finish_provider_job.side_effect = lambda *args: events.append('finish job')
    state.record_enrichment_attempt('key', 'a', {}, now=100)
    assert events == ['begin attempt', 'store attempt', 'commit attempt', 'read configuration', 'select genre', 'finish job']
    state.enrichment.refresh_genre.assert_called_once_with(8, {'a': None, 'b': 'Jazz'}, ['a', 'b'], now=100)


def test_genre_selection_failure_keeps_the_committed_attempt_and_pending_job(attempt_state):
    state = attempt_state
    state.repository.completion_inputs.return_value = {'states': {'rows': []}}
    state.enrichment.refresh_genre.side_effect = OSError('interrupted selection')
    with pytest.raises(OSError, match='interrupted selection'):
        state.record_enrichment_attempt('key', 'a', {}, now=100)
    state.repository.store_attempt.assert_called_once()
    state.repository.finish_provider_job.assert_not_called()


def test_missing_current_subject_cannot_be_saved_as_evidence(state):
    state.repository.attempt_context.return_value = {'subject': None}
    with pytest.raises(ValueError, match='current catalog input'):
        state.record_enrichment_attempt('missing', 'a', {}, now=100)
    state.repository.store_attempt.assert_not_called()
    state.repository.state_transaction.assert_not_called()


@pytest.mark.parametrize('row', [None, {'count': 2, 'error': 'later', 'retry_at': 20}])
def test_retry_report_composes_detached_rows_without_a_writer_or_provider_files(state, row):
    state.repository.retry_status_inputs.return_value = row
    assert state.enrichment_retry_status() == {'count': 2 if row else 0,
        'retry_at': 20 if row else None, 'error': 'later' if row else ''}
    state.repository.state_transaction.assert_not_called()
    state.files.read.assert_not_called()
    state.files.read.assert_not_called()


@pytest.fixture
def expiry_state(state):
    state.repository.expiry_state.return_value = {'gc_cursor': 20, 'gc_after': 0}
    state.repository.expiry_guard.side_effect = nullcontext
    state.repository.expiry_page.return_value = []
    state.files.collecting.side_effect = lambda: nullcontext(True)
    state.repository.unselected_metadata_receipts.return_value = [9, 10]
    state.files.delete_expired_or_missing_reserved.return_value = 2, [9, 10]
    state.repository.retire_file_revisions.return_value = [11]
    state.files.delete_reserved.return_value = 1
    return state


def test_inactive_runtime_does_not_open_files_or_start_collection(state):
    state.repository.expiry_state.return_value = None
    assert state.expire_provider_alternatives(100) == 0
    state.files.collecting.assert_not_called()
    state.repository.state_transaction.assert_not_called()


def test_an_active_reader_defers_collection_without_taking_a_database_writer(expiry_state):
    state = expiry_state
    state.files.collecting.side_effect = lambda: nullcontext(False)
    assert state.expire_provider_alternatives(100) == 0
    state.repository.unselected_metadata_receipts.assert_not_called()
    state.repository.state_transaction.assert_not_called()


def test_alternative_collection_keeps_advancing_while_the_recording_scan_is_deferred(expiry_state):
    state = expiry_state
    state.repository.expiry_state.return_value['gc_after'] = 101
    assert state.expire_provider_alternatives(100) == 2
    state.repository.delete_metadata_receipts.assert_called_once_with([9, 10])
    state.repository.expiry_page.assert_not_called()
    state.repository.store_expiry_cursor.assert_not_called()


def test_an_exhausted_recording_scan_restarts_after_one_hour(expiry_state):
    state = expiry_state
    assert state.expire_provider_alternatives(100) == 2
    state.repository.expiry_page.assert_called_once_with(20, limit=128)
    state.repository.store_expiry_cursor.assert_called_once_with(0, 3700)


def test_collection_keeps_all_candidate_values_and_current_native_revisions(expiry_state):
    state, now = expiry_state, 8 * 86400 + 100
    state.repository.expiry_page.return_value = [{'recording_id': 21,
        'conflicts': [{'id': 12, 'revision': 3, 'updated_at': now}],
        'sources': [{'file_key': 'native-key', 'revision': 5}]}]
    assert state.expire_provider_alternatives(now) == 4
    state.files.read.assert_not_called()
    state.files.write_reserved.assert_not_called()
    assert state.repository.retire_file_revisions.call_args_list == [
        call('conflicts', (12,), (3,)), call('native', ('native-key',), (5,))]
    state.repository.store_expiry_cursor.assert_called_once_with(21, 0)
    state.repository.store_attempt.assert_not_called()
    state.repository.finish_provider_job.assert_not_called()


def test_failed_revision_collection_preserves_the_previous_conflict_head(expiry_state):
    state = expiry_state
    state.repository.expiry_page.return_value = [{'recording_id': 21, 'sources': [],
        'conflicts': [{'id': 12, 'revision': 3, 'updated_at': 0}]}]
    state.files.delete_reserved.side_effect = OSError('full')
    with pytest.raises(OSError, match='full'):
        state.expire_provider_alternatives(8 * 86400)
    state.repository.retire_file_revisions.assert_called_once_with('conflicts', (12,), (3,))
    state.files.delete_reserved.assert_called_once_with([11])
    state.repository.store_expiry_cursor.assert_not_called()


@pytest.fixture
def native_state(state):
    state.repository.capture_inputs.return_value = {
        'entry_id': 7, 'recording_id': 8, 'video_id': 'video', 'native': True, 'layout': 'runtime'}
    state.repository.native_source_inputs.return_value = {'source': None, 'head': None, 'legacy': None}
    return state


def native_observation(value=.2, *, unit='classifier_probability'):
    return MetadataObservation('mood_party', value, 'recording', 'source', 'prediction', unit=unit)


def test_native_result_checks_the_original_subject_before_publishing(native_state):
    state = native_state
    with pytest.raises(SubjectChanged):
        state.record_metadata_observations(7, 'a', [native_observation()], run_id='run', now=10, expected_recording_id=9)
    state.files.write_reserved.assert_not_called()
    state.repository.state_transaction.assert_not_called()


def test_native_result_validates_the_entire_batch_before_any_delivery_or_source(native_state):
    state = native_state
    with pytest.raises(ValueError, match='unit must be bounded text'):
        state.record_metadata_observations(7, 'a', [native_observation(), native_observation(unit=True)], run_id='run', now=10)
    state.files.write_reserved.assert_not_called()
    state.repository.state_transaction.assert_not_called()


def test_failed_native_file_publication_cannot_advance_the_source_or_freshness(native_state):
    state = native_state
    state.files.write_reserved.side_effect = OSError('full')
    with pytest.raises(OSError, match='full'):
        state.record_metadata_observations(7, 'a', [native_observation()], run_id='run', now=10)
    state.repository.store_native_source.assert_not_called()


@pytest.mark.parametrize(('run', 'at', 'value', 'outcome'), [
    ('newer', 30, .2, 'freshness'), ('older', 5, .7, 'ignored'), ('first', 99, .7, 'changed_replay'),
])
def test_native_result_distinguishes_identical_new_deliveries_older_results_and_changed_replays(native_state, run, at, value, outcome):
    state = native_state
    original = native_observation().payload()
    state.repository.native_source_inputs.return_value = {'source': {'revision': 3}, 'legacy': None,
        'head': {'run_id': 'first', 'accepted_at': 10, 'result_hash': native.result_hash([original])}}
    state.files.read.return_value = {'observations': {'mood_party': native.profile_value(original)}}
    if outcome == 'changed_replay':
        with pytest.raises(ValueError, match='cannot change its result'):
            state.record_metadata_observations(7, 'a', [native_observation(value)], run_id=run, now=at)
    else:
        state.record_metadata_observations(7, 'a', [native_observation(value)], run_id=run, now=at)
    state.files.write_reserved.assert_not_called()
    if outcome == 'freshness':
        update = state.repository.store_native_source.call_args.args[4]
        assert update['revision'] is None
        assert update['head']['accepted_at'] == 30
    else:
        state.repository.store_native_source.assert_not_called()


@pytest.mark.parametrize(('after_id', 'limit'), [(-1, 1), (True, 1), (0, 0), (0, 513), (0, True)])
def test_invalid_observation_page_never_reaches_sql_or_files(state, after_id, limit):
    with pytest.raises(ValueError):
        state.metadata_observations('key', after_id=after_id, limit=limit)
    state.repository.observation_inputs.assert_not_called()
    state.files.retained.assert_not_called()


def test_runtime_observation_pages_resume_inside_a_source_in_sorted_field_order(state):
    state.repository.observation_inputs.return_value = {'rows': [
        {'cursor': 2, 'file_key': '["a","recording","8"]', 'provider': 'a',
         'scope': 'recording', 'entity_id': '8', 'revision': 3}]}
    state.files.read.return_value = {'run_id': 'run', 'entry_id': 7, 'recording_id': 8, 'at': 10,
        'observations': {'mood_party': {'value': .2, 'provenance': {}},
                         'bpm': {'value': 120, 'provenance': {}}}}
    page = state.metadata_observations('key', after_id=2 * (1 << 32) + 1, limit=1)
    assert [(row['id'], row['field'], row['value']) for row in page] == [(2 * (1 << 32) + 2, 'mood_party', .2)]
    assert page[0]['delivery_id'] == 'run'
    state.repository.state_transaction.assert_not_called()


@pytest.mark.parametrize(('previous', 'current', 'frontier', 'replace', 'clear', 'restart'), [
    (None, {'fingerprint': 'one', 'status': 'available'}, None, True, False, False),
    ({'fingerprint': 'one', 'status': 'available'}, {'fingerprint': 'two', 'status': 'available'}, None, True, False, True),
    ({'fingerprint': 'one', 'status': 'disabled'}, {'fingerprint': 'one', 'status': 'available'}, None, True, False, True),
    ({'fingerprint': 'one', 'status': 'available'}, {'fingerprint': 'one', 'status': 'disabled'}, {'cursor': 4}, True, True, False),
    ({'fingerprint': 'one', 'status': 'disabled'}, {'fingerprint': 'one', 'status': 'disabled'}, {'cursor': 4}, False, True, False),
])
def test_configuration_change_calculates_only_its_own_refresh_actions(state, previous, current, frontier, replace, clear, restart):
    state.repository.configuration_inputs.return_value.update(configuration={'a': previous} if previous else {}, frontiers={'a': frontier})
    state._configure_providers({'a': current})
    args = state.repository.store_configuration_changes.call_args.args
    assert args[0] == [dict(provider='a', current=current, replace=replace, clear=clear, restart=restart)]
    assert isinstance(args[1], int) and args[1] > 0


def test_unchanged_configuration_does_not_acquire_a_writer(state):
    current = {'fingerprint': 'one', 'status': 'available'}
    state.repository.configuration_inputs.return_value['configuration'] = {'a': current}
    state._configure_providers({'a': current})
    state.repository.state_transaction.assert_not_called()
    state.repository.store_configuration_changes.assert_not_called()


def test_refresh_preserves_newer_retries_and_completed_results_and_keeps_dormant_jobs(state):
    current = {'fingerprint': 'new', 'status': 'available'}
    frontier = {'cursor': 0, 'cutoff': 1000000, 'fingerprint': 'new', 'revision': 1}
    state.repository.provider_refresh_pending.return_value = True
    rows = [
        dict(id=1, first_enriched_at=1, at=1, status='found', last_attempt=10, completed_attempt=10),
        dict(id=2, first_enriched_at=1, at=2, status='retry', last_attempt=11, completed_attempt=10),
        dict(id=3, first_enriched_at=1, at=2, status='found', last_attempt=11, completed_attempt=11),
        dict(id=4, first_enriched_at=None, at=None, status=None, last_attempt=0, completed_attempt=0),
        dict(id=5, first_enriched_at=None, at=1, status='found', last_attempt=10, completed_attempt=10)]
    state.repository.refresh_inputs.return_value = dict(configuration=current, frontier=frontier, runtime=True, rows=rows)
    assert state._advance_provider_refresh('a', current)
    state.repository.store_refresh_page.assert_called_once_with('a', frontier, [1, 2, 5], 5)
    state.repository.refresh_inputs.assert_called_once_with('a', RECONCILE_BATCH)


def test_configuration_replaced_during_refresh_does_not_publish_a_stale_page(state):
    state.repository.provider_refresh_pending.return_value = True
    state.repository.refresh_inputs.return_value = dict(configuration={'fingerprint': 'new', 'status': 'available'},
        frontier={'fingerprint': 'new'}, runtime=True, rows=[])
    assert not state._advance_provider_refresh('a', {'fingerprint': 'old', 'status': 'available'})
    state.repository.store_refresh_page.assert_not_called()
    state.repository.clear_provider_refresh.assert_not_called()


def test_empty_refresh_page_finishes_its_frontier(state):
    current = {'fingerprint': 'new', 'status': 'available'}
    state.repository.provider_refresh_pending.return_value = True
    state.repository.refresh_inputs.return_value = dict(configuration=current, frontier={'fingerprint': 'new'}, runtime=True, rows=[])
    assert not state._advance_provider_refresh('a', current)
    state.repository.clear_provider_refresh.assert_called_once_with('a')


def test_reconciliation_admits_bounded_coverage_batches_and_stops_on_configuration_change(state):
    state.repository.missing_provider_coverages.side_effect = None
    state.repository.missing_provider_coverages.return_value = {'a': list(range(1, RECONCILE_BATCH + 1))}
    state.repository.missing_provider_coverage.return_value = list(range(RECONCILE_BATCH + 1, 2 * RECONCILE_BATCH + 1))
    state.repository.admit_provider_coverage.side_effect = [True, False]
    current = {'fingerprint': 'one', 'status': 'available'}
    state.reconcile_provider_configuration({'a': current, 'disabled': {'fingerprint': 'two', 'status': 'disabled'}})
    assert state.repository.admit_provider_coverage.call_args_list == [
        call('a', current, list(range(1, RECONCILE_BATCH + 1))),
        call('a', current, list(range(RECONCILE_BATCH + 1, 2 * RECONCILE_BATCH + 1)))]
    state.repository.missing_provider_coverages.assert_called_once_with({'a': current}, limit=RECONCILE_BATCH)
    state.repository.missing_provider_coverage.assert_called_once_with('a', after_id=RECONCILE_BATCH, limit=RECONCILE_BATCH)
