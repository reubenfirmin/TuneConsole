"""Group evidence coordination with mocked SQL and file owners."""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.controllers.group_evidence import GroupEvidence
from yt_playlist.core.evidence_ledger import EvidenceLedger
from yt_playlist.repos.recommendation_outputs import CollectionProgress, OrphanCollector
from yt_playlist.repos.group_evidence import GroupEvidenceRepo

pytestmark = pytest.mark.usefixtures('no_database')


@pytest.fixture
def evidence():
    repo = create_autospec(GroupEvidenceRepo, instance=True, spec_set=True)
    ledger = create_autospec(EvidenceLedger, instance=True, spec_set=True)
    output_collector = create_autospec(OrphanCollector, spec_set=True)
    active = []

    @contextmanager
    def admission():
        active.append(True)
        try:
            yield
        finally:
            active.pop()

    service = GroupEvidence(repo, lambda: ledger, admission, output_collector, admission)
    return service, ledger, active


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
        assert not active
        yield None if blocked else paths

    def protected(names, owners):
        assert active
        return {'kept.json'}

    def remove(owned):
        assert active
        return CollectionProgress(files=1)

    collector = SimpleNamespace(candidates=candidates, owners=[('group_versions', 'definition_filename')],
                                remove_unowned=Mock(side_effect=remove))
    service.repository.protected_output_files.side_effect = protected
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
    service.retire(['expired'])
    service.repository.retire.assert_called_once_with(['expired'])
