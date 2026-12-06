"""Exercise unchanged Stop/replacement assertions with ordinary file readers."""
import pytest

from tests.web.check_radio_priority_boundaries_review import (
    test_old_http_occurrences_cannot_change_stopped_or_replaced_session as check_boundary,
)


@pytest.mark.parametrize('boundary', ['stop', 'replacement'])
def test_file_database_preserves_full_http_stop_boundary(
        file_backed_store, monkeypatch, boundary):
    check_boundary(file_backed_store, monkeypatch, boundary)
