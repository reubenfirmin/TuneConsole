"""The local audit inventory is reachable and readable on desktop."""
from pathlib import Path

import pytest
from playwright.sync_api import expect

from yt_playlist.composition import updatecheck


@pytest.fixture(autouse=True)
def development_build(monkeypatch):
    monkeypatch.setattr(updatecheck, 'is_dev_install', lambda: True)


@pytest.mark.parametrize('width', [1440])
def test_worker_jobs_from_tools_audit(live_app, page, request, width):
    page.set_viewport_size({'width': width, 'height': 900})
    page.goto(live_app + '/playlists')
    if width == 1024:
        page.get_by_role('button', name='Navigation menu', exact=True).click()
    page.get_by_role('button', name='Tools').click()
    page.locator('.tools-pop').get_by_role('link', name='Audit').click()
    page.locator('.audit-tabs').get_by_role('link', name='Worker jobs').click()
    expect(page.get_by_role('heading', name='Worker jobs')).to_be_visible()
    expect(page.get_by_role('heading', name='Past 60 minutes')).to_be_visible()
    expect(page.locator('.wa-phase-label')).to_have_text(['Idle', 'Read', 'Finalize'])
    expect(page.locator('.wa-phase-track')).to_have_count(1)
    expect(page.locator('.wa-phase-track > .wa-phase-fill')).to_have_count(3)
    expect(page.get_by_role('table')).to_have_count(4)
    groups = page.locator('.wa-group')
    assert groups.locator('h2').all_text_contents()[0].strip().startswith('Frequent checks')
    assert groups.locator('h2').all_text_contents()[-1].strip().startswith('On request or occasionally')
    jobs = page.locator('[data-worker-job]')
    keys = jobs.evaluate_all('(rows) => rows.map(row => row.dataset.workerJob)')
    assert keys and len(keys) == len(set(keys))
    catalog = page.locator('[data-worker-job="catalog_groom"]')
    expect(groups.first.locator('[data-worker-job="catalog_groom"]')).to_be_visible()
    expect(groups.last.locator('[data-worker-job="spotify_transfer"]')).to_be_visible()
    expect(catalog.locator('.wa-purpose')).to_have_text('Link versions of a song')
    expect(catalog.locator('.wa-schedule')).to_be_visible()
    expect(page.locator('[data-worker-job="enrichment"]')).to_be_visible()
    expect(page.locator('.audit-tabs').get_by_role('link', name='Worker jobs')).to_have_attribute('aria-current', 'page')
    expect(page.locator('main')).to_have_css('opacity', '1')
    output = Path(request.config.getoption('output'))
    if width == 1024:
        assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
    expect(page.locator('.wa-details')).to_have_count(0)
    for table in page.get_by_role('table').all():
        expect(table.locator('thead th')).to_have_text([
            'Job and purpose', 'When it runs', 'Last ran', 'Duration', 'Result',
            'Runs in 24 hours', 'Time in 24 hours',
            'Read / finalize (1h)', 'Max finalize (1h)',
        ])
        assert table.evaluate('el => el.scrollWidth <= el.parentElement.clientWidth')
        heading = table.get_by_role('button', name='Job and purpose', exact=True)
        heading.click()
        titles = table.locator('tbody th.wa-name').evaluate_all(
            'cells => cells.map(cell => cell.firstChild.textContent.trim())')
        assert titles == sorted(titles, key=str.casefold)
        heading.press('Enter')
        assert table.locator('tbody th.wa-name').evaluate_all(
            'cells => cells.map(cell => cell.firstChild.textContent.trim())') == list(reversed(titles))
    purpose = catalog.locator('.wa-purpose')
    assert 'excluding repeated songs from generated playlists' in purpose.get_attribute('title')
    expect(catalog.locator('td').nth(1)).to_be_empty()
    expect(catalog.locator('td').nth(2)).to_be_empty()
    expect(catalog.locator('td').nth(3)).to_be_empty()
    expect(catalog.locator('td').nth(4)).to_be_empty()
    expect(catalog.locator('td').nth(5)).to_be_empty()
    page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
    page.screenshot(path=str(output / f'worker-jobs-top-{width}.png'))
    page.screenshot(path=str(output / f'worker-jobs-{width}.png'), full_page=True)
    if width == 1440:
        catalog.screenshot(path=str(output / 'worker-jobs-catalog-row.png'))


def test_worker_run_details_from_the_shared_ledger(live_app, page, request):
    from yt_playlist.controllers.worker_executions import WorkerExecutions
    from yt_playlist.core.paths import logs_dir
    from yt_playlist.core.worker_ledger import WorkerLedger

    from types import SimpleNamespace
    clock = SimpleNamespace(tick=0.)
    executions = WorkerExecutions(WorkerLedger(logs_dir() / 'worker-executions'),
                                  now=lambda: -60 + clock.tick, monotonic=lambda: clock.tick)
    def finish(seconds, count):
        clock.tick += seconds
        return count
    executions.run('catalog_groom', finish, .125, 7)
    executions.run('catalog_work_evidence', finish, 12, 4)
    executions.run('enrichment', finish, 2, 9)
    with pytest.raises(ValueError):
        executions.run('radio_now', lambda: (finish(.125, 0), int('failed')))
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(live_app + '/worker-audit')
    catalog = page.locator('[data-worker-job="catalog_groom"]')
    expect(catalog).to_contain_text('Completed: 7 processed')
    expect(catalog.locator('td').nth(1)).not_to_be_empty()
    expect(catalog.locator('td').nth(2)).to_have_text('125.0 ms')
    expect(catalog.locator('td').nth(4)).to_have_text('1')
    expect(catalog.locator('td').nth(5)).to_have_text('125.0 ms')
    frequent = page.get_by_role('table').first
    frequent.get_by_role('button', name='Duration', exact=True).click()
    durations = frequent.locator('tbody tr[data-duration]:not([data-duration=""])')
    assert durations.evaluate_all('rows => rows.map(row => Number(row.dataset.duration))') == [.125, 2, 12]
    frequent.get_by_role('button', name='Time in 24 hours', exact=True).click()
    assert frequent.locator('tbody tr[data-runtime]:not([data-runtime=""])').evaluate_all(
        'rows => rows.map(row => Number(row.dataset.runtime))') == [.125, 2, 12]
    output = Path(request.config.getoption('output'))
    catalog.screenshot(path=str(output / 'worker-ledger-completed.png'))
    radio = page.locator('[data-worker-job="radio_now"]')
    expect(radio).to_contain_text('Failed')
    expect(radio.locator('td').nth(4)).to_have_text('1')
    radio.screenshot(path=str(output / 'worker-ledger-failed.png'))


@pytest.mark.parametrize('width', [1440])
def test_hourly_phase_values_and_numeric_sorting(live_app, page, request, width):
    from contextvars import Context
    from types import SimpleNamespace
    from yt_playlist.controllers.worker_executions import WorkerExecutions
    from yt_playlist.core.paths import logs_dir
    from yt_playlist.core.worker_coordinator import finalize
    from yt_playlist.core.worker_ledger import WorkerLedger

    clock = SimpleNamespace(tick=0.)
    executions = WorkerExecutions(WorkerLedger(logs_dir() / 'worker-executions'),
        now=lambda: -3599 + clock.tick, monotonic=lambda: clock.tick)
    def advance(seconds):
        clock.tick += seconds
    def work(read, *finalizers):
        advance(read)
        for duration in finalizers:
            finalize(advance, duration)
        return 7
    advance(600)
    executions.run('catalog_groom', work, 300, 100)
    advance(180)
    executions.run('enrichment', work, 150, 50, 5)
    def catalog():
        advance(285)
        # A radio turn finishes while the catalog sweep is still in progress.
        Context().run(executions.run, 'radio_session', work, 5)
        return work(10, .125)
    executions.run('catalog_work_evidence', catalog, skip_empty=True)
    advance(3600 - clock.tick)
    executions.observe(force=True)

    page.set_viewport_size({'width': width, 'height': 1080 if width == 1920 else 900})
    page.goto(live_app + '/playlists')
    if width == 1024:
        page.get_by_role('button', name='Navigation menu', exact=True).click()
    page.get_by_role('button', name='Tools').click()
    page.locator('.tools-pop').get_by_role('link', name='Audit').click()
    page.locator('.audit-tabs').get_by_role('link', name='Worker jobs').click()
    expect(page.get_by_role('heading', name='Past 60 minutes')).to_be_visible()
    expected = {'catalog_groom': (['75.0%', '25.0%'], '1 min 40.0 s'),
                'enrichment': (['73.2%', '26.8%'], '50.00 s'),
                'catalog_work_evidence': (['100.0%', '0.0%'], '125.0 ms')}
    for key, (percentages, maximum) in expected.items():
        row = page.locator(f'[data-worker-job="{key}"]')
        expect(row.locator('.wa-phase-values > span')).to_have_text(percentages)
        expect(row.locator('td').last).to_have_text(maximum)
        assert row.locator('.wa-phase-values').evaluate('el => el.scrollWidth <= el.clientWidth')
    assert float(page.locator('[data-phase="read"]').get_attribute('data-seconds')) >= 750
    assert float(page.locator('[data-phase="finalize"]').get_attribute('data-seconds')) >= 155.125
    expect(page.locator('.wa-phase-track')).to_have_count(1)
    geometry = page.locator('.wa-phase-track').evaluate('''track => ({
        width: track.getBoundingClientRect().width,
        segments: [...track.children].map(segment => {
            const box = segment.getBoundingClientRect();
            return {x: box.x, y: box.y, width: box.width};
        })
    })''')
    segments = geometry['segments']
    assert len(segments) == 3
    for previous, following in zip(segments, segments[1:]):
        assert following['y'] == previous['y']
        assert following['x'] == pytest.approx(previous['x'] + previous['width'], abs=.1)
    seconds = page.locator('.wa-phase-item').evaluate_all(
        'items => items.map(item => Number(item.dataset.seconds))')
    assert sum(seconds) == pytest.approx(3600, abs=1)
    for segment, duration in zip(segments, seconds):
        assert segment['width'] / geometry['width'] == pytest.approx(duration / 3600, abs=.001)
    for table in page.get_by_role('table').all():
        assert table.evaluate('el => el.scrollWidth <= el.parentElement.clientWidth')
    frequent = page.get_by_role('table').first
    keys = list(expected)
    for heading, dataset in [('Read / finalize (1h)', 'finalize'), ('Max finalize (1h)', 'maxfinalize')]:
        frequent.get_by_role('button', name=heading, exact=True).click()
        values = frequent.locator('tbody tr').evaluate_all(
            '(rows, args) => rows.filter(row => args.keys.includes(row.dataset.workerJob)).map(row => Number(row.dataset[args.field]))',
            {'keys': keys, 'field': dataset})
        assert len(values) == 3 and values == sorted(values)
    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
    output = Path(request.config.getoption('output'))
    page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
    page.screenshot(path=str(output / f'worker-hourly-top-{width}.png'))
    page.screenshot(path=str(output / f'worker-hourly-full-{width}.png'), full_page=True)
    frequent.screenshot(path=str(output / f'worker-hourly-table-{width}.png'))
    for key in expected:
        page.locator(f'[data-worker-job="{key}"]').screenshot(
            path=str(output / f'worker-hourly-{key}-{width}.png'))
