"""A prepared library must retain its existing owner's onboarding file."""
from pathlib import Path
import threading

from tests.library_image.capture import capture
from yt_playlist.core.onboarding_progress import MAIN_PATH, OnboardingProgress


def test_actual_library_capture_preserves_saved_onboarding(file_backed_store, tmp_path):
    store = file_backed_store
    expected = store.onboarding_progress.record(1000., unlocked=MAIN_PATH,
                                               setup_complete=True, complete_at=900.)
    assert expected['complete_at'] == 900.
    source = Path(store.conn.execute('PRAGMA database_list').fetchone()[2])
    destination = tmp_path / 'captured'
    destination.mkdir()
    capture(source, destination)
    copied = OnboardingProgress(destination / 'state.db.onboarding', threading.RLock()).read()
    assert copied == expected
