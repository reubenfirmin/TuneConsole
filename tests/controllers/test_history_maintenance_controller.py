"""History maintenance orders independent owners without opening SQLite."""
from contextlib import nullcontext
from unittest.mock import Mock, create_autospec

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.controllers.history_maintenance import HistoryMaintenance
from yt_playlist.repos.history_files import HistoryRepairFiles
from yt_playlist.repos.history import HistoryRepo

pytestmark = pytest.mark.usefixtures('no_database')


@pytest.fixture
def maintenance():
    def mock(cls):
        return create_autospec(cls, instance=True, spec_set=True)
    service = HistoryMaintenance(mock(HistoryRepo), mock(HistoryRepairFiles), nullcontext)
    service.repository.verified_imports.return_value = [
        {'id': 1, 'account_id': 3, 'coverage_start': 10 * 86400 + 10, 'coverage_end': 20 * 86400 + 10},
        {'id': 2, 'account_id': 4, 'coverage_start': 40 * 86400, 'coverage_end': 50 * 86400}]
    service.repository.contradicted_observations.return_value = [{'id': 8, 'account_id': 3}]
    service.repository.verified_imports_repaired.return_value = None
    return service


def test_verified_repair_excludes_partial_days_and_keeps_disjoint_account_windows(maintenance):
    maintenance.repair_verified_imports()
    maintenance.repository.contradicted_observations.assert_called_once_with([(3, 11, 19), (4, 40, 49)], 1)


def test_repair_publishes_recovery_before_deletion_and_acknowledges_last(maintenance):
    order = Mock()
    order.attach_mock(maintenance.files.publish, 'file')
    order.attach_mock(maintenance.repository.delete_observations, 'delete')
    order.attach_mock(maintenance.repository.save_verified_imports_repaired, 'ack')
    maintenance.repair_verified_imports()
    assert [call[0] for call in order.mock_calls] == ['file', 'delete', 'ack']
    maintenance.repository.delete_observations.assert_called_once_with([8])
    watermark = maintenance.repository.save_verified_imports_repaired.call_args.args[0]
    maintenance.repository.verified_imports_repaired.return_value = watermark
    maintenance.repair_verified_imports()
    assert maintenance.files.publish.call_count == 1


@pytest.mark.parametrize('owner,method', [('files', 'publish'), ('repository', 'delete_observations')])
def test_failed_repair_leaves_watermark_pending(maintenance, owner, method):
    getattr(getattr(maintenance, owner), method).side_effect = OSError('injected failure')
    maintenance.repair_verified_imports()
    maintenance.repository.save_verified_imports_repaired.assert_not_called()
    if owner == 'files':
        maintenance.repository.delete_observations.assert_not_called()


def test_no_verified_import_cannot_authorize_repair(maintenance):
    maintenance.repository.verified_imports.return_value = []
    maintenance.repair_verified_imports()
    maintenance.repository.contradicted_observations.assert_not_called()
    maintenance.files.publish.assert_not_called()


def test_empty_repair_acknowledges_without_allocating_recovery(maintenance):
    maintenance.repository.contradicted_observations.return_value = []
    maintenance.repair_verified_imports()
    maintenance.files.publish.assert_not_called()
    maintenance.repository.delete_observations.assert_not_called()
    maintenance.repository.save_verified_imports_repaired.assert_called_once()


def test_older_newly_verified_interval_is_part_of_repair_identity(maintenance):
    maintenance.repair_verified_imports()
    watermark = maintenance.repository.save_verified_imports_repaired.call_args.args[0]
    maintenance.repository.verified_imports_repaired.return_value = watermark
    maintenance.repository.verified_imports.return_value[0]['coverage_end'] += 86400
    maintenance.repair_verified_imports()
    assert maintenance.files.publish.call_count == 2
    assert maintenance.repository.save_verified_imports_repaired.call_args.args[0] != watermark


