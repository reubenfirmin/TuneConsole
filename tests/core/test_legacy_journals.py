"""Unowned journal files respect read leases and the collection grace period."""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

from yt_playlist.controllers.managed_file_retention import ManagedFileRetention
from yt_playlist.core import fao
from yt_playlist.core.file_collection import retained_reader
from tests.legacy_journal_fixture import legacy_journal_page


def test_unowned_journal_pages_wait_for_the_reader_and_grace_period(tmp_path):
    root = tmp_path / 'state.db.legacy-journals'
    page = legacy_journal_page(root, 'artist', {'old': {'diagnostic': True}})
    unrelated = root / 'artist' / page.parent.name / 'keep.json'
    fao.write(unrelated, b'{}')
    repository = Mock()
    repository.reservation.side_effect = lambda _domain: nullcontext()
    repository.required.return_value = False
    collector = ManagedFileRetention(SimpleNamespace(), repository, [(root, 'legacy-journals')], [])
    now = fao.read(page).info.ctime_ns / 1e9
    try:
        assert collector.maintain(now) == 0
        with retained_reader(root):
            assert collector.maintain(now + 31 * 86400) == 0
            assert page.exists()
        assert collector.maintain(now + 31 * 86400) == 2
        assert not page.exists()
        assert not unrelated.exists()
    finally:
        collector.close()
