"""Inspect the existing fresh-arrival workflow after its card animation settles."""
from pathlib import Path

from tests.browser.test_onboarding_start_browser import (
    test_partial_sync_opens_ready_mixes_without_reloading_or_waiting_for_enrichment as partial_arrival,
)


def test_fresh_partial_arrival_settled_composition(live_app, store, page, request):
    partial_arrival(live_app, store, page, 1440)
    # The dismissed welcome button leaves the pointer over the first card.
    # Inspect the ordinary idle board rather than its intentional hover dimming.
    page.mouse.move(20, 20)
    page.locator('main').evaluate('''el => Promise.allSettled(
        el.getAnimations({subtree: true})
          .filter(animation => animation.effect.getComputedTiming().iterations !== Infinity)
          .map(animation => animation.finished))''')
    page.wait_for_function('''() => {
        const cards = [...document.querySelectorAll('#home-mode-cards .gen-card')];
        return cards.length === 4 && cards.every(card => getComputedStyle(card).opacity === '1');
    }''')
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(output / 'fresh-partial-arrival-settled.png'), full_page=True)
