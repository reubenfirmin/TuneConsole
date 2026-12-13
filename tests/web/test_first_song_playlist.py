"""Bounded first-song playlist creation logs timeouts cleanly without tracebacks."""
import logging
import threading

from yt_playlist.core.activity import Activity
from yt_playlist.controllers.youtube import first_song_playlist


def test_timeout_defers_without_traceback_and_unexpected_error_keeps_traceback(caplog):
    release = threading.Event()
    activity = Activity()
    try:
        with caplog.at_level(logging.INFO, logger='yt_playlist.controllers.youtube.first_song_playlist'):
            result = first_song_playlist._bounded(
                activity,
                lambda: release.wait(5),
                wait=0.02,
                what='playlist=1033',
            )
            assert result is None
            timeout_records = [
                r for r in caplog.records
                if 'First-song playlist creation deferred: playlist=1033' in r.getMessage()
            ]
            assert len(timeout_records) == 1
            assert timeout_records[0].exc_info is None

            release.set()
            assert activity.wait(5)
            caplog.clear()

            def boom():
                raise RuntimeError('unexpected mirror error')

            result = first_song_playlist._bounded(activity, boom, wait=2.0, what='playlist=1034')
            assert result is None
            error_records = [
                r for r in caplog.records
                if 'First-song playlist creation deferred: playlist=1034' in r.getMessage()
            ]
            assert len(error_records) == 1
            assert error_records[0].exc_info is not None
            assert error_records[0].exc_info[0] is RuntimeError
    finally:
        release.set()
        activity.close_admission('shutdown')
        activity.wait(5)
        activity.coordinator.shutdown()
