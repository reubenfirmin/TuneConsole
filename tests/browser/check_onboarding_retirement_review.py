"""Independent outstanding-request and completion boundary checks."""
from pathlib import Path

from playwright.sync_api import expect

from tests.browser.test_onboarding_retirement import growth_reads, running
from yt_playlist.core.onboarding_progress import MAIN_PATH
from yt_playlist.rec import account_growth


def test_completion_cancels_pending_vibe_request_and_does_not_resume(
        file_backed_store, page, stalled_routes):
    store = file_backed_store
    store.onboarding_progress.record(1, usable=MAIN_PATH[:-1], setup_complete=True)
    requests = growth_reads(page)
    page.route('**/home/vibes-access', lambda route: stalled_routes.append(route))
    page.clock.install()
    model = 'Alpine.$data(document.querySelector(".home-growth"))'
    with running(store) as url:
        with page.expect_response('**/home/growth'):
            page.goto(url + '/?panel=unlocks#unlocks')
        expect(page.locator('.festival-map')).to_be_visible()
        page.wait_for_function(f'!{model}.refreshing')
        assert not page.evaluate(f'{model}.growth.complete')
        page.evaluate(f'{model}.growth.vibes_access = false')
        page.evaluate("document.querySelector('.home-growth').dispatchEvent(new CustomEvent('home-vibes-access-request'))")
        page.wait_for_function(f'{model}.checkingVibes === true')
        assert stalled_routes
        store.onboarding_progress.record(2, usable=('recent',))
        # A normal growth response announces completion while the independent
        # Vibe-access read is still waiting for a reply.
        page.evaluate("document.querySelector('.home-growth').dispatchEvent(new CustomEvent('home-growth-request'))")
        page.wait_for_function(f'{model}.growth.complete === true')
        page.wait_for_function(f'{model}.checkingVibes === false')
        assert page.evaluate(f'{model}.growthRequests.signal.aborted')
        count = len(requests)
        page.clock.fast_forward(32000)
        for event in ('home-growth-request', 'home-vibes-access-request'):
            page.evaluate('(event) => document.querySelector(".home-growth").dispatchEvent(new CustomEvent(event))', event)
        page.clock.run_for(500)
        assert len(requests) == count
        assert account_growth.view(store, 1000000)['complete']
        destination = Path('/tmp/tuneconsole-root-review-2104-incremental-20261205.png')
        page.screenshot(path=str(destination), full_page=True)


def test_existing_late_mix_recovery_with_file_only_growth_endpoint(
        live_app, store, page, request):
    from tests.browser.test_onboarding_start_browser import (
        test_returning_home_recovers_a_late_mix_without_restarting_setup as recovery_workflow,
    )

    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    observed = []
    page.on('request', lambda request: observed.append(request.url)
            if '/home/growth' in request.url else None)
    # #2113 repaired the existing test's transport matcher. Exercise that test
    # directly and independently inspect the status requests it observes.
    recovery_workflow(live_app, store, page, output)
    assert observed and all(url.endswith('/home/growth') for url in observed)
