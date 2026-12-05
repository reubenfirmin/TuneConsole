"""Wait for a newly created playlist to propagate before switching the YouTube Music tab."""
import logging
import time

from yt_playlist.core.activity import WorkBudgetExceeded, WorkClosing, work_budget

logger = logging.getLogger(__name__)
PLAYLIST_READY_TIMEOUT_S = 30


def _playlist_ready(client, playlist_id):
    try:
        return bool((client.get_playlist(playlist_id, limit=1) or {}).get("tracks"))
    except Exception:
        return False


def navigate_when_ready(client, bridge, ytm_id, watch_url, *, intent, tries=20, interval_s=1.5,
                        sleep=None, timeout_s=PLAYLIST_READY_TIMEOUT_S):
    """Poll on a background thread; leave the current tab alone when propagation times out."""
    sleep = sleep or time.sleep
    deadline = time.monotonic() + timeout_s
    # Bridge reads honor this budget while waiting. Twenty 30-second network
    # timeouts must not turn a nominal 30-second handoff into ten minutes.
    try:
        with work_budget(timeout_s):
            for index in range(tries):
                if not bridge.playback_intent_current(intent) or not bridge.connected:
                    return False
                if time.monotonic() >= deadline:
                    break
                if _playlist_ready(client, ytm_id) and time.monotonic() < deadline:
                    return bridge.send_control({"type": "navigate", "url": watch_url}, intent=intent)
                if index < tries - 1:
                    sleep(max(0, min(interval_s, deadline - time.monotonic())))
    except WorkClosing:
        return False
    except WorkBudgetExceeded:
        pass
    logger.warning("playlist %s not confirmed ready after ~%.0fs; skipping the YTM switch",
                   ytm_id, tries * interval_s)
    return False
