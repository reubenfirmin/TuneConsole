"""Conflict resolution uses mocked persistence and explicit file evidence."""
from unittest.mock import create_autospec
from contextlib import contextmanager, nullcontext

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.controllers.enrichment import Enrichment
from yt_playlist.controllers.enrichment_state import EnrichmentState
from yt_playlist.controllers.metadata_choices import MetadataChoices
from yt_playlist.core.metadata_contract import ALTERNATIVE_SECONDS
from yt_playlist.repos.metadata_runtime import Capture
from yt_playlist.repos.metadata_observations import SubjectChanged
from yt_playlist.core.metadata_values import Value
from yt_playlist.repos.metadata_runtime_files import RuntimeMetadataFiles
from yt_playlist.repos.enrichment import EnrichmentRepo
from yt_playlist.repos.enrichment_state import EnrichmentStateRepo

pytestmark = pytest.mark.usefixtures('no_database')


@pytest.fixture
def enrichment():
    repo = create_autospec(EnrichmentRepo, instance=True, spec_set=True)
    choices = create_autospec(MetadataChoices, instance=True, spec_set=True)
    choices.choose.return_value = 14
    repo.conflict_inputs.return_value = {'entry_id': 7, 'recording_id': 2, 'layout': 'runtime', 'conflicts': []}
    repo.provider_inputs.return_value = {'entry_id': 7, 'recording_id': 2, 'video_id': 'video',
        'layout': 'runtime', 'attempts': False, 'sources': {}, 'genre': None, 'provider_at': None}
    repo.reserve_file.return_value = 257
    repo.reserve_conflict_identity.return_value = 12
    repo.alternative_references.return_value = {}
    files = create_autospec(RuntimeMetadataFiles, instance=True, spec_set=True)
    files.write_reserved.side_effect = lambda records: nullcontext()
    files.retained.side_effect = nullcontext
    files.read.return_value = {}
    return Enrichment(repo, choices, files)


@pytest.fixture
def provider_state(enrichment):
    repo = create_autospec(EnrichmentStateRepo, instance=True, spec_set=True)
    subject = {'entry_id': 7, 'recording_id': 2, 'video_id': 'video'}
    repo.capture_inputs.return_value = subject
    repo.attempt_context.return_value = {'layout': 'runtime', 'subject': subject,
        'recording_id': 2, 'cycle': 10, 'previous': None, 'provider_id': 3, 'attempt': None}
    repo.completion_inputs.return_value = {'states': {'rows': [], 'subject': subject}}
    repo.reserve_file.return_value = 257
    return EnrichmentState(repo, enrichment.choices, enrichment.files, enrichment, lambda: ['a', 'b'])


@pytest.mark.parametrize(('previous', 'current', 'answers', 'expected'), [
    ('discovery_import', 'Trip Hop', {'a': 'Trip Hop', 'b': 'Electronic'}, ('Electronic', 'b')),
    ('a', 'Trip Hop', {'a': None, 'b': 'Electronic'}, ('Electronic', 'b')),
    ('a', 'Trip Hop', {'a': 'Trip Hop', 'b': 'Electronic', 'c': 'Electronic'}, ('Electronic', 'b')),
    ('a', 'Rock', {'a': 'Rock', 'b': 'Rock'}, None),
    ('a', 'Psybient', {'a': None, 'b': None}, None),
    ('a', 'Trip Hop', {'a': 'Trip Hop', 'b': 'Electronic'}, ('Electronic', 'b')),
    ('conflict_resolution', 'Trip Hop', {'a': 'Electronic', 'b': 'Electronic'}, None),
    ('user', None, {'a': 'Electronic'}, None),
])
def test_refresh_selects_sole_provider_or_unique_agreement(enrichment, previous, current, answers, expected):
    enrichment.repository.genre_refresh_input.return_value = {
        'entry_id': 7, 'source': previous, 'genre': current, 'attempts': False}
    enrichment.refresh_genre(2, answers, ['a', 'b', 'c'], now=10)
    if expected:
        enrichment.choices.select.assert_called_once_with(7, 'genre', *expected, now=10)
    else:
        enrichment.choices.select.assert_not_called()


@pytest.mark.parametrize('proven', [False, True])
def test_refresh_uses_proven_retained_answers_without_recapturing_results(enrichment, provider_state, proven):
    enrichment.repository.genre_refresh_input.return_value = {
        'entry_id': 7, 'source': None, 'genre': None, 'attempts': True}
    provider_state.repository.completion_inputs.return_value['states']['rows'] = [
        {'provider_id': 3, 'state': {'recording_id': 2, 'provider': 'a', 'at': 9, 'status': 'found'}}]
    enrichment.files.read.return_value = {'recording_id': 2 if proven else 99,
        'entry_id': 7, 'input_video_id': 'video', 'fields': {'genre': 'Jazz'}}
    provider_state._complete_provider(2, 'b', {}, ['a', 'b'], 10)
    assert enrichment.choices.select.called is proven
    if proven:
        enrichment.choices.select.assert_called_once_with(7, 'genre', 'Jazz', 'a', now=10)
    enrichment.files.write_reserved.assert_not_called()


@pytest.mark.parametrize(('field', 'value', 'column', 'prepared'), [
    ('year', '1995', 'mb_year', '1995'), ('genre', '', 'genre', ''),
    ('bpm', '120', 'bpm', 120.0), ('bpm', '', 'bpm', None),
    ('popularity', '4', 'popularity', 4), ('danceability', 'bad', 'danceability', 'bad'),
])
def test_resolution_prepares_the_metadata_choice_before_marking_conflict(enrichment, field, value, column, prepared):
    events = []
    enrichment.repository.conflict_inputs.return_value['conflicts'] = [conflict(0, field=column)]
    enrichment.choices.choose.side_effect = lambda *args, **kwargs: events.append('choice') or 14
    enrichment.repository.mark_resolved.side_effect = lambda *args, **kwargs: events.append('conflict')
    enrichment.resolve_conflict(7, field, value, now=10)
    enrichment.choices.choose.assert_called_once_with(7, column, prepared, source='conflict_resolution', now=10)
    args, kwargs = enrichment.repository.mark_resolved.call_args
    assert args == (7, field, 14, 10) and kwargs['revision'] == 4
    assert kwargs['file_record']['data']['resolution'] == ['conflict_resolution', prepared, 10]
    assert events == ['choice', 'conflict']


@pytest.mark.parametrize('field', ['unknown', 'energy'])
def test_invalid_field_does_not_write_a_choice_or_conflict(enrichment, field):
    with pytest.raises(ValueError, match='not a writable enrichment field'):
        enrichment.resolve_conflict(7, field, 'value', now=10)
    assert not enrichment.choices.mock_calls
    assert not enrichment.repository.mock_calls
    assert not enrichment.resolve_enrichment_candidate(7, field, 'value', now=10)


@pytest.mark.parametrize(('current', 'offered', 'value', 'accepted'), [
    (None, [{'provider': 'a', 'value': 120}], '120', True),
    (120.0, [], '120.0', True), (None, [], '', True),
    ('Rock', [{'provider': 'a', 'value': 'Jazz'}], 'Unseen', False),
])
def test_accepts_only_a_current_or_offered_value(enrichment, current, offered, value, accepted):
    enrichment.repository.resolution_inputs.return_value = {
        'entry_id': 7, 'current': current, 'evidence': {'reference': (12, 3)}}
    enrichment.files.read.return_value = {'candidates': offered}
    assert enrichment.resolve_enrichment_candidate(99, 'genre', value, now=10) is accepted
    enrichment.repository.resolution_inputs.assert_called_once_with(99, 'genre', column='genre')
    if accepted:
        enrichment.choices.choose.assert_called_once_with(7, 'genre', value, source='conflict_resolution', now=10)
    else:
        enrichment.choices.choose.assert_not_called()


@pytest.mark.parametrize('offset', [0, 0.01, -1])
def test_runtime_resolution_keeps_old_offers(enrichment, offset):
    now = ALTERNATIVE_SECONDS + 100
    enrichment.repository.resolution_inputs.return_value = {
        'entry_id': 7, 'current': 'Rock', 'evidence': {'reference': (12, 3), 'updated_at': now}}
    enrichment.files.read.return_value = {'candidates': [{'provider': 'a', 'value': 'Jazz', 'at': 100 + offset}]}
    assert enrichment.resolve_enrichment_candidate(7, 'genre', 'Jazz', now=now)
    enrichment.files.read.assert_called_once_with('conflicts', (12,), 3)
    enrichment.choices.choose.assert_called_once()


def test_missing_conflict_is_not_a_successful_resolution(enrichment):
    enrichment.repository.resolution_inputs.return_value = None
    assert not enrichment.resolve_enrichment_candidate(7, 'genre', 'Rock', now=10)
    enrichment.choices.choose.assert_not_called()


def test_choice_failure_leaves_conflict_unresolved(enrichment):
    enrichment.choices.choose.side_effect = OSError('choice unavailable')
    with pytest.raises(OSError, match='choice unavailable'):
        enrichment.resolve_conflict(7, 'genre', 'Rock', now=10)
    enrichment.repository.mark_resolved.assert_not_called()


def test_resolution_receipt_failure_propagates_after_the_choice(enrichment):
    enrichment.repository.conflict_inputs.return_value['conflicts'] = [conflict(0)]
    enrichment.repository.mark_resolved.side_effect = RuntimeError('resolution interrupted')
    with pytest.raises(RuntimeError, match='resolution interrupted'):
        enrichment.resolve_conflict(7, 'genre', 'Rock', now=10)
    enrichment.choices.choose.assert_called_once_with(7, 'genre', 'Rock', source='conflict_resolution', now=10)


def conflict(status, *, field='genre'):
    return {'id': 12, 'entry_id': None, 'recording_id': 2, 'field': field,
            'status': status, 'revision': 3, 'evidence': {'reference': (12, 3)}}


@pytest.mark.parametrize(('status', 'offered', 'expected', 'writes'), [
    (1, 'Rock', 1, False), (1, 'Jazz', 1, True), (2, 'Rock', 0, True),
    (0, 'Rock', 0, False), (0, 'Jazz', 0, True),
])
def test_new_offers_preserve_a_user_resolution_and_reopen_automatic_convergence(
        enrichment, status, offered, expected, writes):
    row = conflict(status)
    enrichment.files.read.return_value = {'candidates': [{'provider': 'a', 'value': 'Rock', 'at': 9}]}
    enrichment.repository.conflict_inputs.return_value['conflicts'] = [row]
    enrichment.upsert_conflict(7, 'genre', [{'provider': 'a', 'value': offered}], now=10)
    if writes:
        args = enrichment.repository.store_conflict.call_args.args
        assert args[3] == expected
        assert args[2][0]['value'] == offered
    else:
        enrichment.repository.store_conflict.assert_not_called()
        enrichment.files.write_reserved.assert_not_called()
    enrichment.choices.select.assert_not_called()


@pytest.mark.parametrize('refreshed', [{'a'}, {'a', 'b'}, None])
def test_a_failed_or_skipped_provider_keeps_its_previous_offer(enrichment, refreshed):
    enrichment.repository.conflict_inputs.return_value['conflicts'] = [conflict(0)]
    enrichment.files.read.return_value = {'candidates': [
        {'provider': 'a', 'value': 'Rock', 'at': 9}, {'provider': 'b', 'value': 'Pop', 'at': 9}]}
    enrichment.upsert_conflict(7, 'genre', [{'provider': 'a', 'value': 'Jazz'}],
                               now=10, refreshed_providers=refreshed)
    candidates = enrichment.repository.store_conflict.call_args.args[2]
    assert [candidate['provider'] for candidate in candidates] == ['a', 'b']


def test_evidence_capture_finishes_before_the_conflict_repository_unit(enrichment):
    writing = False
    events = []

    @contextmanager
    def transaction():
        nonlocal writing
        writing = True
        events.append('begin conflict')
        try:
            yield
        finally:
            writing = False
            events.append('commit conflict')

    def read(*args, **kwargs):
        assert not writing
        events.append('read evidence')
        return {'at': 9}

    @contextmanager
    def publish(records):
        assert not writing
        events.append('publish file')
        yield

    def store(*args, **kwargs):
        assert writing
        events.append('store conflict')

    enrichment.repository.conflict_transaction.side_effect = transaction
    enrichment.repository.alternative_references.return_value = {'a': {'provider_id': 3, 'at': 9}}
    enrichment.files.read.side_effect = read
    enrichment.files.write_reserved.side_effect = publish
    enrichment.repository.store_conflict.side_effect = store
    enrichment.upsert_conflict(99, 'year', [{'provider': 'a', 'value': '1995'}], now=10)
    assert events == ['read evidence', 'publish file', 'begin conflict', 'store conflict', 'commit conflict']
    enrichment.files.read.assert_called_once_with('alternatives', (2, 3), 9., missing=True)
    assert enrichment.repository.store_conflict.call_args.kwargs['scope'] == 'release'


def test_failed_offer_capture_cannot_publish_a_conflict(enrichment):
    enrichment.files.write_reserved.side_effect = OSError('capture failed')
    with pytest.raises(OSError, match='capture failed'):
        enrichment.upsert_conflict(7, 'genre', [{'provider': 'a', 'value': 'Rock'}], now=10)
    enrichment.repository.conflict_transaction.assert_not_called()
    enrichment.repository.store_conflict.assert_not_called()


def test_runtime_reuse_keeps_an_old_offer(enrichment):
    now = ALTERNATIVE_SECONDS + 100
    facts = enrichment.repository.conflict_inputs.return_value
    facts['layout'] = 'runtime'
    enrichment.repository.alternative_references.return_value = {'a': {'provider_id': 3, 'at': now - 1}}
    enrichment.repository.reserve_conflict_identity.return_value = 12
    enrichment.files.read.return_value = {'at': 100}
    enrichment.upsert_conflict(7, 'genre', [{'provider': 'a', 'value': 'Rock'}], now=now)
    record, = enrichment.files.write_reserved.call_args.args[0]
    assert (record['kind'], record['owner'], record['revision'], record['file_id'], record['data']) == (
        'conflicts', (12,), 1, 257, {'candidates': [{'provider': 'a', 'value': 'Rock', 'at': 100}]})
    enrichment.choices.select.assert_not_called()


def test_failed_runtime_document_does_not_advance_the_sql_head(enrichment):
    facts = enrichment.repository.conflict_inputs.return_value
    facts['layout'] = 'runtime'
    enrichment.repository.alternative_references.return_value = {}
    enrichment.repository.reserve_conflict_identity.return_value = 12
    enrichment.files.write_reserved.side_effect = OSError('publication failed')
    with pytest.raises(OSError, match='publication failed'):
        enrichment.upsert_conflict(7, 'genre', [{'provider': 'a', 'value': 'Rock'}], now=10)
    enrichment.repository.store_conflict.assert_not_called()


def test_conflict_changed_during_file_publication_does_not_replace_newer_head(enrichment):
    facts = {**enrichment.repository.conflict_inputs.return_value, 'layout': 'runtime'}
    enrichment.repository.conflict_inputs.side_effect = [facts, facts, {**facts, 'recording_id': 3}]
    enrichment.repository.alternative_references.return_value = {}
    enrichment.repository.reserve_conflict_identity.return_value = 12
    with pytest.raises(SubjectChanged, match='changed during file publication'):
        enrichment.upsert_conflict(7, 'genre', [{'provider': 'a', 'value': 'Rock'}], now=10)
    enrichment.files.write_reserved.assert_called_once()
    enrichment.repository.store_conflict.assert_not_called()


@pytest.mark.parametrize(('evidence', 'status', 'identities'), [
    ({'a': 'Rock', 'b': 'Rock'}, 0, [12]), ({'a': 'Rock'}, 0, []),
    ({'a': 'Rock', 'c': 'Rock'}, 0, []), ({'a': 'Rock', 'b': 'Rock'}, 1, []),
])
def test_convergence_needs_every_previous_provider_and_two_current_answers(enrichment, evidence, status, identities):
    enrichment.repository.conflict_inputs.return_value['conflicts'] = [conflict(status, field='mb_year')]
    enrichment.files.read.return_value = {'candidates': [
        {'provider': 'a', 'value': 'Rock'}, {'provider': 'b', 'value': 'Pop'}]}
    enrichment.retire_agreed_conflicts(7, {'year': evidence}, now=10)
    enrichment.repository.mark_converged.assert_called_once_with('runtime', identities, 10)


@pytest.mark.parametrize(('field', 'value', 'previous', 'genre', 'wins'), [
    ('bpm', 120, None, None, True), ('bpm', 120, 'catalog_import', None, True),
    ('bpm', 120, 'first', None, False), ('bpm', 120, 'second', None, True),
    ('genre', 'Progressive Rock', 'first', 'Rock', False),
    ('genre', 'Rock', 'first', 'Progressive Rock', False),
    ('genre', 'Jazz', 'first', 'Rock', False),
    ('genre', 'Jazz', 'second', 'Rock', False),
])
def test_provider_precedence_applies_to_non_genre_fields(enrichment, field, value, previous, genre, wins):
    enrichment.repository.provider_inputs.return_value.update(sources={field: previous}, genre=genre)
    assert enrichment.apply_provider_fields(7, 'second', {field: value}, providers=('first', 'second'), now=10) == {}
    assert enrichment.choices.select.called is wins
    if wins:
        enrichment.choices.select.assert_called_once_with(7, field, value, 'second', now=10)


def test_missing_provider_values_and_non_metadata_fields_do_not_erase_selections(enrichment):
    enrichment.apply_provider_fields(7, 'a', {'genre': '', 'bpm': None, 'art': 'cover', 'unsupported': 'x'}, now=10)
    enrichment.choices.select.assert_not_called()
    enrichment.files.write_reserved.assert_not_called()


def test_provider_answer_is_published_before_genre_selection(enrichment, provider_state):
    enrichment.repository.genre_refresh_input.return_value = {'entry_id': 7, 'source': None, 'genre': None}
    events = []
    @contextmanager
    def publish(records):
        events.append('publish')
        yield
    enrichment.files.write_reserved.side_effect = publish
    provider_state.repository.store_attempt.side_effect = lambda *args, **kwargs: events.append('store')
    enrichment.choices.select.side_effect = lambda *args, **kwargs: events.append('select')
    provider_state.record_enrichment_attempt('key', 'a', {'genre': 'Jazz'}, now=10)
    assert events == ['publish', 'store', 'select']
    enrichment.choices.select.assert_called_once_with(7, 'genre', 'Jazz', 'a', now=10)
    enrichment.repository.conflict_transaction.assert_not_called()


def test_failed_evidence_capture_does_not_select_genre(enrichment, provider_state):
    enrichment.files.write_reserved.side_effect = OSError('capture interrupted')
    with pytest.raises(OSError, match='capture interrupted'):
        provider_state.record_enrichment_attempt('key', 'a', {'genre': 'Jazz'}, now=10)
    enrichment.choices.select.assert_not_called()
    provider_state.repository.store_attempt.assert_not_called()


def test_evidence_is_saved_even_when_a_higher_priority_provider_wins(enrichment, provider_state):
    enrichment.repository.provider_inputs.return_value.update(sources={'bpm': 'first'})
    captured, _ = provider_state.capture_provider_result(7, 'second', {'bpm': 120}, run_id='run', now=10)
    enrichment.apply_provider_fields(7, 'second', captured.fields, delivery_id=captured,
        providers=('first', 'second'), now=10)
    provider_state.record_enrichment_attempt('key', 'second', captured.fields, delivery_id=captured,
        run_id='run', now=10)
    record, = enrichment.files.write_reserved.call_args.args[0]
    assert record['data']['fields'] == {'bpm': 120}
    provider_state.repository.store_attempt.assert_called_once()
    enrichment.choices.select.assert_not_called()


@pytest.mark.parametrize('at', [10, 11])
def test_runtime_replayed_capture_cannot_overwrite_newer_state(enrichment, at):
    enrichment.repository.provider_inputs.return_value['provider_at'] = at
    captured = Capture(7, 2, 'video', 'a', b'{"genre":"Jazz"}', 'run', 10)
    assert enrichment.apply_provider_fields(7, 'a', {'genre': 'Jazz'}, delivery_id=captured, now=20) == {}
    enrichment.choices.select.assert_not_called()


@pytest.mark.parametrize('captured', [
    3, Capture(8, 2, 'video', 'a', b'{"genre":"Jazz"}', 'run', 10),
    Capture(7, 3, 'video', 'a', b'{"genre":"Jazz"}', 'run', 10),
    Capture(7, 2, 'other', 'a', b'{"genre":"Jazz"}', 'run', 10),
    Capture(7, 2, 'video', 'b', b'{"genre":"Jazz"}', 'run', 10),
    Capture(7, 2, 'video', 'a', b'{"genre":"Rock"}', 'run', 10),
])
def test_runtime_selection_rejects_a_different_captured_input_or_value(enrichment, captured):
    with pytest.raises(ValueError):
        enrichment.apply_provider_fields(7, 'a', {'genre': 'Jazz'}, delivery_id=captured, now=20)
    enrichment.choices.select.assert_not_called()


def test_provider_selection_follows_the_exact_captured_result(enrichment, provider_state):
    captured, _ = provider_state.capture_provider_result(7, 'a', {'bpm': 120}, run_id='run', now=10)
    assert enrichment.apply_provider_fields(7, 'a', {'bpm': 120}, delivery_id=captured, now=10) == {}
    enrichment.choices.select.assert_called_once_with(7, 'bpm', 120, 'a', now=10)
    enrichment.choices.select.reset_mock()
    with pytest.raises(ValueError, match='differ'):
        enrichment.apply_provider_fields(7, 'a', {'bpm': 121}, delivery_id=captured, now=10)
    enrichment.choices.select.assert_not_called()


@pytest.mark.parametrize(('entry', 'video', 'age', 'selected'), [
    (7, 'video', 0, ['mb_year']), (8, 'other', 0, []),
    (7, 'video', ALTERNATIVE_SECONDS, ['mb_year']),
])
def test_cached_runtime_fields_preserve_recording_and_item_scope_at_any_age(enrichment, entry, video, age, selected):
    now = ALTERNATIVE_SECONDS + 100
    enrichment.repository.alternative_references.return_value = {'a': {'provider_id': 3, 'at': now - age}}
    enrichment.files.read.return_value = {'recording_id': 2, 'entry_id': entry, 'input_video_id': video,
                                         'fields': {'genre': 'Jazz', 'year': '1995'}}
    assert enrichment.reuse_provider_fields(7, 'a', {'genre': 'Jazz', 'year': '1995'}, now=now) is None
    assert [call.args[1] for call in enrichment.choices.select.call_args_list] == selected


@pytest.mark.parametrize(('field', 'entry', 'selected'), [
    ('bpm', 8, True), ('mb_year', 8, False),
    ('title', 8, False), ('mb_year', 7, True),
])
def test_cached_answers_require_proven_scope(enrichment, field, entry, selected):
    enrichment.repository.alternative_references.return_value = {'a': {'provider_id': 3, 'at': 9}}
    enrichment.files.read.return_value = {'recording_id': 2, 'entry_id': entry,
        'input_video_id': 'video', 'fields': {field: 'answer'}}
    assert enrichment.reuse_provider_fields(7, 'a', {field: 'answer'}, now=10) is None
    assert enrichment.choices.select.called is selected
    enrichment.files.write_reserved.assert_not_called()


def test_recording_answer_reuse_needs_no_new_evidence_publication(enrichment):
    enrichment.repository.alternative_references.return_value = {'a': {'provider_id': 3, 'at': 9}}
    enrichment.files.read.return_value = {'recording_id': 2, 'entry_id': 8,
        'input_video_id': 'other', 'fields': {'bpm': 120}}
    enrichment.reuse_provider_fields(7, 'a', {'bpm': 120}, now=10)
    enrichment.choices.select.assert_called_once_with(7, 'bpm', 120, 'a', now=10)
    enrichment.files.write_reserved.assert_not_called()


def test_cached_answer_must_match_its_retained_observation(enrichment):
    enrichment.repository.alternative_references.return_value = {'a': {'provider_id': 3, 'at': 9}}
    enrichment.files.read.return_value = {'recording_id': 2, 'entry_id': 7,
        'input_video_id': 'video', 'fields': {'bpm': 120}}
    enrichment.reuse_provider_fields(7, 'a', {'bpm': 121}, now=10)
    enrichment.choices.select.assert_not_called()


@pytest.mark.parametrize(('layout', 'source', 'current', 'hint', 'selected'), [
    ('runtime', 'catalog_import', 'Rock', None, True),
    ('runtime', 'discovery_import', 'Rock', None, True),
    ('runtime', 'a', 'Rock', None, False),
    ('evidence', 'a', 'Rock', 'Rock', True),
    ('evidence', 'a', 'Jazz', 'Rock', False),
])
def test_direct_findings_replace_only_current_import_hints(enrichment, layout, source, current, hint, selected):
    hints = [{'entry_id': 8, 'source': 'import', 'value': Value('value', text=hint)}] if hint else []
    enrichment.repository.hint_inputs.return_value = {'entry_id': 7, 'layout': layout,
        'fields': {'genre': {'source': source, 'current': current, 'hints': hints}}}
    enrichment.replace_catalog_hints(99, {'genre': 'Blues'})
    assert enrichment.choices.select.called is selected
    if selected:
        enrichment.choices.select.assert_called_once_with(7, 'genre', 'Blues', 'catalog_hint_replacement')


def test_failed_hint_selection_leaves_the_hint_active(enrichment):
    enrichment.repository.hint_inputs.return_value = {'entry_id': 7, 'layout': 'runtime',
        'fields': {'genre': {'source': 'catalog_import', 'current': 'Rock', 'hints': []}}}
    enrichment.choices.select.side_effect = OSError('interrupted')
    with pytest.raises(OSError, match='interrupted'):
        enrichment.replace_catalog_hints(7, {'genre': 'Blues'})
    enrichment.files.write_reserved.assert_not_called()
