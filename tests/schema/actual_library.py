"""Use the private actual-library snapshot prepared by the test-library manager."""
import pytest

from tests.library_image.fixtures import managed_database


def copy_readonly_library(path, destination, monkeypatch, report):
    managed = managed_database(path, report)
    if managed is None:
        pytest.skip('Actual-library checks require ./scripts/test-library.py')
    return managed
