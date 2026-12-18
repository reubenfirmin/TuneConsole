"""Completion clocks do not reset when feature outputs refresh."""
from yt_playlist.rec.account_growth import MAIN_PATH, MAIN_UNLOCKS_GRACE_S


def test_existing_mature_completion_keeps_its_clock(store):
    now = 20 * 86400
    candidate = now - MAIN_UNLOCKS_GRACE_S
    store.onboarding_progress.record(now, usable=MAIN_PATH, complete_at=candidate)
    store.onboarding_progress.record(now + 100, usable=MAIN_PATH, complete_at=now)
    assert store.onboarding_progress.read()['complete_at'] == candidate


def test_new_completion_keeps_its_clock_through_output_loss(store):
    now = 20 * 86400
    store.onboarding_progress.record(now - 100, usable=MAIN_PATH[:-1])
    assert store.onboarding_progress.read()['complete_at'] is None
    store.onboarding_progress.record(now, usable=('recent',))
    store.onboarding_progress.record(now + 5 * 86400, facts={'mixes': False, 'recent_ready': False})
    assert store.onboarding_progress.read()['complete_at'] == now
