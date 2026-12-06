"""Independent discovery and rendered inspection of the corrected job inventory."""
from pathlib import Path
import json

import pytest
from playwright.sync_api import expect


@pytest.mark.browser
def test_current_on_air_jobs_from_ordinary_audit_navigation(live_app, page, monkeypatch, request):
    from yt_playlist.core import updatecheck

    monkeypatch.setattr(updatecheck, 'is_dev_install', lambda: True)
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({'width': 1920, 'height': 1080})
    page.goto(live_app + '/playlists')
    expect(page.locator('main')).to_have_css('opacity', '1')
    page.get_by_role('button', name='Tools', exact=True).click()
    audit = page.locator('.tools-pop').get_by_role('link', name='Audit', exact=True)
    expect(audit).to_be_visible()
    page.locator('.tools-pop').evaluate('''async el => {
        await Promise.all(el.getAnimations({subtree: true})
            .filter(animation => animation.effect.getComputedTiming().iterations !== Infinity)
            .map(animation => animation.finished.catch(() => {})));
    }''')
    expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
    page.screenshot(path=str(output / 'inventory-tools-audit-entry.png'))
    audit.click()
    worker_jobs = page.locator('.audit-tabs').get_by_role('link', name='Worker jobs', exact=True)
    expect(worker_jobs).to_be_visible()
    worker_jobs.click()
    expect(page.get_by_role('heading', name='Worker jobs', exact=True)).to_be_visible()
    expect(page.locator('main')).to_have_css('opacity', '1')
    for retired in ('playlist_navigation', 'radio_directions'):
        expect(page.locator(f'[data-worker-job="{retired}"]')).to_have_count(0)
    expected = {
        'radio_launch': ('On Air playlist creation', 'Save the new On Air session'),
        'radio_tuning': ('On Air tuning', 'Apply On Air tuning'),
        'radio_preview_refill': ('On Air stream refill', 'Refill the selected stream'),
        'radio_stream_replacement': ('On Air stream choices', 'Prepare alternative streams'),
        'radio_queue_refill': ('On Air saved queue', 'Continue the saved On Air queue'),
    }
    observed = []
    for key, (title, purpose) in expected.items():
        row = page.locator(f'[data-worker-job="{key}"]')
        expect(row).to_have_count(1)
        row.scroll_into_view_if_needed()
        expect(row).to_be_visible()
        expect(row.locator('th')).to_contain_text(title)
        summary = row.locator('.wa-purpose')
        expect(summary).to_have_text(purpose)
        summary.hover()
        description = summary.get_attribute('title')
        schedule = row.locator('.wa-schedule').inner_text()
        assert description and schedule
        observed.append({'key': key, 'title': title, 'purpose': purpose,
                         'description': description, 'schedule': schedule})
        row.screenshot(path=str(output / f'inventory-{key}.png'))
    table = page.locator('[data-worker-job="radio_launch"]').locator('xpath=ancestor::table')
    heading = table.get_by_role('button', name='Job and purpose', exact=True)
    heading.click()
    names = table.locator('tbody th.wa-name').evaluate_all(
        'cells => cells.map(cell => cell.firstChild.textContent.trim())')
    assert names == sorted(names, key=str.casefold)
    table.screenshot(path=str(output / 'inventory-on-demand-table-current-1920.png'))
    page.screenshot(path=str(output / 'inventory-on-demand-current-1920.png'))
    page.screenshot(path=str(output / 'inventory-complete-current-1920.png'), full_page=True)
    (output / 'inventory-current-rows.json').write_text(json.dumps(observed, indent=2))
