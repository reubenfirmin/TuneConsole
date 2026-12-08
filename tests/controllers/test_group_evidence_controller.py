"""Group evidence coordination with mocked SQL and file owners."""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.controllers.group_evidence import GroupEvidence
from yt_playlist.core.evidence_ledger import EvidenceLedger
from yt_playlist.repos.group_evidence_files import GroupEvidenceFiles
from yt_playlist.repos.recommendation_outputs import CollectionProgress
from yt_playlist.repos.group_evidence import GroupEvidenceRepo

pytestmark = pytest.mark.usefixtures('no_database')


@pytest.fixture
def evidence():
    repo = create_autospec(GroupEvidenceRepo, instance=True, spec_set=True)
    ledger = create_autospec(EvidenceLedger, instance=True, spec_set=True)
    files = create_autospec(GroupEvidenceFiles, instance=True, spec_set=True)
    active = []

    @contextmanager
    def admission():
        active.append(True)
        try:
            yield
        finally:
            active.pop()

    service = GroupEvidence(repo, lambda: ledger, admission, files, admission)
    return service, ledger, active


def context():
    return {'group_id': 'current-group', 'recommendation_generations': [7]}


def test_retained_owner_is_prepared_before_sql(evidence):
    service, _ledger, _active = evidence
    service.retain('pending', 'reader', context(), 10, strict=True, recommendations=[7])
    owner = service.repository.retain.call_args.args[0]
    assert (owner.kind, owner.identity, owner.generation, owner.versions) == (
        'pending', 'reader', None, ())
    assert service.repository.retain.call_args.kwargs == {'strict': True, 'recommendations': [7]}


def test_invalid_owner_is_rejected_before_sql(evidence):
    service, _ledger, _active = evidence
    with pytest.raises(ValueError, match='Invalid musical group evidence owner'):
        service.retain('pending', '', context(), 10, strict=True, recommendations=[])
    service.repository.retain.assert_not_called()


def test_prepared_publication_reference_is_resolved_from_the_ledger_before_sql(evidence):
    service, ledger, _active = evidence
    ledger.get.return_value = context()
    service.replace_prepared('album_prepared', {'context': {'artifact': 'saved-context'}}, 10)
    kind, surface, operations, generations = service.repository.replace_prepared.call_args.args
    assert (kind, surface, generations) == ('prepared', 'album_prepared', [])
    assert operations[0] == ('proposal:album_prepared:context', [7])
    ledger.get.assert_called_once_with('artifact', 'saved-context')
    assert all(operation[1] == [] for operation in operations[1:])


def test_missing_prepared_context_is_rejected(evidence):
    service, _ledger, _active = evidence
    with pytest.raises(ValueError, match='Listening group context is no longer retained'):
        service.replace_prepared('album_prepared', {'context': {'artifact': 'missing'}}, 10)
    service.repository.replace_prepared.assert_not_called()


def test_choice_contexts_do_not_create_group_dependencies(evidence):
    service, ledger, _active = evidence
    service.replace_prepared('album_prepared', {'choice_context': context(), 'album_choice_context': context()}, 10)
    ledger.get.assert_not_called()
    assert all(references == [] for _identity, references in
               service.repository.replace_prepared.call_args.args[2])


def test_recommendation_only_context_keeps_its_explicit_references(evidence):
    service, _ledger, _active = evidence
    service.replace_prepared('album_prepared', {'context': {'recommendation_generations': [7]}}, 10)
    assert service.repository.replace_prepared.call_args.args[2][0] == (
        'proposal:album_prepared:context', [7])


def test_prepared_envelope_does_not_decode_its_unrelated_payload(evidence):
    service, _ledger, _active = evidence
    service.replace_prepared('album_prepared', {'codec': 'opaque', 'data': 'not decoded', 'context': context()}, 10)
    kind, surface, operations, _generations = service.repository.replace_prepared.call_args.args
    assert (kind, surface) == ('prepared', 'album_prepared')
    assert operations[0] == ('proposal:album_prepared:context', [7])


def test_retired_trial_namespace_does_not_retain_references(evidence):
    service, ledger, _active = evidence
    assert service.replace_prepared('model_pair:trial:mixes', {'context': {'artifact': 'old'}}, 10) is None
    ledger.get.assert_not_called()
    service.repository.replace_prepared.assert_not_called()


def test_mix_orphans_are_verified_under_admission_before_sql_deletion(evidence):
    service, ledger, active = evidence
    service.repository.mix_menu_ids.return_value = ['present', 'missing']

    def contains(kind, identity):
        assert active and kind == 'opportunity'
        return identity == 'present'

    ledger.contains.side_effect = contains
    assert service.collect_unpublished_mixes(limit=2) == 1
    service.repository.remove_unpublished_mixes.assert_called_once_with(['missing'], 2)
    assert service._orphan_after == 'missing' and not active


def test_file_failure_keeps_orphan_cursor_and_sql_unchanged(evidence):
    service, ledger, active = evidence
    service.repository.mix_menu_ids.return_value = ['unknown']
    ledger.contains.side_effect = OSError('unreadable file')
    with pytest.raises(OSError):
        service.collect_unpublished_mixes()
    service.repository.remove_unpublished_mixes.assert_not_called()
    assert service._orphan_after == '' and not active


@pytest.mark.parametrize('blocked', [False, True])
def test_output_collection_combines_sql_facts_inside_the_file_protection(evidence, blocked):
    service, _ledger, active = evidence
    paths = ['kept.json', 'orphan.json']

    @contextmanager
    def candidates():
        assert active
        yield None if blocked else paths

    collector = SimpleNamespace(candidates=candidates, owners=[('group_versions', 'definition_filename')],
                                remove_unowned=Mock(return_value=CollectionProgress(files=1)))
    service.repository.protected_output_files.return_value = {'kept.json'}
    result = service.collect_output_files(collector)
    assert not active
    if blocked:
        assert result.blocked
        service.repository.protected_output_files.assert_not_called()
        collector.remove_unowned.assert_not_called()
    else:
        assert result.files == 1
        collector.remove_unowned.assert_called_once_with({'kept.json'})


def test_offer_retirement_explicitly_requests_its_mix_sql_rows(evidence):
    service, _ledger, _active = evidence
    service.retire('offer', ['expired'])
    service.repository.retire.assert_called_once_with('offer', ['expired'], mixes=True)
