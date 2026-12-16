from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.repos import mood
from yt_playlist.repos.rec_signals import RecSignalsRepo

pytestmark = pytest.mark.usefixtures('no_database')


def _repo():
    store = SimpleNamespace(_lock=nullcontext(), conn=MagicMock(), _snapshot_revisions=None)
    return RecSignalsRepo(store), store.conn


def test_mood_retention_passes_count_and_explicit_age_without_creating_a_time_purge(monkeypatch):
    calls = []
    monkeypatch.setattr(mood, 'record', lambda conn, keys, direction, now, *, cap, prune_before=None:
                        calls.append((keys, direction, now, cap, prune_before)))
    signals, _ = _repo()
    signals.record_mood(['song'], -1, 1000)
    signals.record_mood(['song'], 1, 2000, prune_before=100)
    assert calls == [
        (['song'], -1, 1000, 200, None),
        (['song'], 1, 2000, 200, 100),
    ]


@pytest.mark.parametrize('limit,expected', [(None, 200), (0, 0), (500, 500)])
def test_history_limit_only_defaults_when_unspecified(monkeypatch, limit, expected):
    calls = []
    monkeypatch.setattr(mood, 'recent', lambda conn, passed: calls.append(passed) or [])
    signals, _ = _repo()
    signals.recent_mood_events(limit)
    assert calls == [expected]
