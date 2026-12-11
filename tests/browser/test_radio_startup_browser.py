"""A stopped Radio checkpoint must not hide the launcher after app restart."""
from concurrent.futures import ThreadPoolExecutor

from playwright.sync_api import expect

from tests.radio_session_support import poc, play
from tests.onboarding_support import publish_personal_mix
from tests.home_fixture_support import returning_listener


def test_restart_with_stopped_radio_keeps_the_seed_grid_visible(poc, store, page, live_app):
    store.settings.set_setting("last_sync_at", "1")
    store.settings.set_setting("onboard_dismissed", "1")
    publish_personal_mix(store, now=1)
    returning_listener(store, 'radio')
    c, _, frames, *_ = poc
    c.start()
    # Playwright owns an event loop on this thread. The synchronous controller
    # drives its async bridge on its normal worker thread.
    with ThreadPoolExecutor(max_workers=1) as worker:
        worker.submit(play, c, "v1").result(timeout=5)
    assert c.stop()['ok']
    c.stop_workers()
    assert c.work.wait(5)
    c.seeds()
    # The new app must preserve the explicit Stop instead of restoring this
    # saved episode or treating player presentation as a new launch.
    page.goto(f"{live_app}/#radio")
    seeds = page.locator(".radio-seeds")
    launch = page.get_by_role("status", name="Starting radio")
    expect(seeds).to_be_visible()
    expect(page.locator(".radio-seed")).to_have_count(16)
    expect(launch).to_be_hidden()
    for _ in range(3):
        page.evaluate("async () => { await Alpine.$data(document.querySelector('.radio-home')).refresh(); }")
        expect(seeds).to_be_visible()
        expect(launch).to_be_hidden()
    assert not any(frame['type'] == 'navigate' for frame in frames)
