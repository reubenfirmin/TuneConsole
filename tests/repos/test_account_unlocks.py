"""Completion clocks migrate once and do not reset when feature outputs refresh."""
from yt_playlist.core.migrations.onboarding_upgrade import prior_story_unlock_at
from yt_playlist.rec.account_growth import MAIN_PATH, MAIN_UNLOCKS_GRACE_S


def test_existing_story_evidence_backfills_mature_completion(store):
    now = 20 * 86400
    views = {'recent': {'views': 2, 'last_shown': now - 86400},
             'old': {'views': 1, 'last_shown': now - 4 * 86400}}
    candidate = prior_story_unlock_at(views, now)
    assert candidate <= now - MAIN_UNLOCKS_GRACE_S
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


def test_no_story_evidence_does_not_restart_grace_for_existing_complete_account():
    now = 20 * 86400
    mature = now - MAIN_UNLOCKS_GRACE_S
    assert prior_story_unlock_at({}, now) == mature
    assert prior_story_unlock_at({'future': {'views': 1, 'last_shown': now + 1}}, now) == mature
    assert prior_story_unlock_at({'recent': {'views': 2, 'last_shown': now - 86400}}, now) == mature
    assert prior_story_unlock_at({'old': {'views': 2, 'last_shown': now - 10 * 86400}}, now) == now - 10 * 86400 - 6 * 3600
    assert prior_story_unlock_at({}, now, first_live_at=now - 100) == now
