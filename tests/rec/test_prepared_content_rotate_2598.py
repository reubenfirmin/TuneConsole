"""Verify #2598 PreparedContent.rotate routes through coordinator writer finalization."""
from dataclasses import replace
from unittest.mock import patch

import pytest

from tests.genre_catalog_support import bound_catalog
from tests.recommendation_support import seed_publication_subjects
from yt_playlist.core.activity import WorkBudgetExceeded
from yt_playlist.core.worker_coordinator import WorkerCoordinator
from yt_playlist.rec import progressive


def _seed_queue(store, count=3):
    items = [
        dict(
            key=f'rotate-track-{i}|artist-{i}',
            title=f'Rotate Track {i}',
            artist=f'Artist {i}',
            video_id=f'rot-{i}',
            genre=('Techno', 'Jazz', 'Rock')[i % 3],
        )
        for i in range(count)
    ]
    recordings = seed_publication_subjects(store, items)
    ids = [recordings[item['key']] for item in items]
    with store.conn:
        store.conn.executemany(
            'UPDATE recordings SET bpm=?,danceability=?,music_key=? WHERE id=?',
            [(100 + i, 0.5, 'C', rid) for i, rid in enumerate(ids)],
        )
    return [row[0] for row in store.prepared_content.pending(count)]


def test_progressive_capture_rotates_on_budget_or_failure_under_coordinator(
        file_backed_store, monkeypatch):
    bound_catalog(monkeypatch, entries=(('techno', 'Techno'), ('jazz', 'Jazz'), ('rock', 'Rock')))
    monkeypatch.setenv('YT_PLAYLIST_AUDIO_VIBES', '0')
    monkeypatch.setenv('YT_PLAYLIST_AUDIO_VIBE_MODEL', '')
    store = file_backed_store
    before_keys = _seed_queue(store, count=3)
    assert len(before_keys) == 3

    coordinator = WorkerCoordinator(store)
    prep = progressive.Preparation(store, budget=replace(progressive.Budget(), batch=2))
    try:
        # Case 1: Capture yields WorkBudgetExceeded (unpublished -> _advance_capture rotates batch via finalize).
        with patch.object(progressive.vibe_preparation, 'recording_steps', side_effect=WorkBudgetExceeded('slice')):
            assert coordinator.submit(lambda: prep.capture(1000.0)).result(15) is False
        after_budget_keys = [key for key, _rev in store.prepared_content.pending(10)]
        assert set(after_budget_keys) == set(before_keys)
        assert after_budget_keys[:2] != before_keys[:2]

        # Case 2: Unexpected exception in capture rotates the failing batch via finalize without masking the error.
        prep2 = progressive.Preparation(store, budget=replace(progressive.Budget(), batch=2))
        with patch.object(progressive.vibe_preparation, 'recording_steps', side_effect=RuntimeError('capture boom')):
            with pytest.raises(RuntimeError, match='capture boom'):
                coordinator.submit(lambda: prep2.capture(1001.0)).result(15)
        after_error_keys = [key for key, _rev in store.prepared_content.pending(10)]
        assert set(after_error_keys) == set(before_keys)
        assert after_error_keys != after_budget_keys
    finally:
        coordinator.shutdown()
        assert coordinator.join(5)
