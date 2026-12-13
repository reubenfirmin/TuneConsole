"""The enrichment page distinguishes overall progress from successive refresh runs."""
from pathlib import Path

import pytest
from playwright.sync_api import expect


def test_first_completion_is_visible_without_any_repeat_runs(live_app, store, page, request):
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(f'{live_app}/enrich')
    expect(page.get_by_text('No checks recorded yet.')).to_be_visible()
    entry = store.tracks.upsert_track('single-check', 'One song', 'Artist', None, 200)
    recording = store.tracks.catalog_subject(entry)['recording_id']
    store.enrichment_queue.mark_recordings_enriched([recording], now=1_795_600_000.)
    page.reload()
    chart = page.get_by_role('region', name='Enrichment run chart')
    expect(page.get_by_text('Checked at least once')).to_be_visible()
    expect(chart.locator('.enrich-first-series .enrich-run-dot')).to_be_visible()
    expect(chart.locator('.enrich-first-series title')).to_have_text('First checks: 1 track')
    expect(chart.locator('.enrich-run-readout:visible')).to_contain_text('First checks · 1 track')
    expect(chart.locator('.enrich-run-label')).to_have_count(0)
    expect(chart.locator('.enrich-repeat-series')).to_have_count(0)
    page.screenshot(path=Path(request.config.getoption('output')) / 'enrichment-first-check.png', full_page=True)


@pytest.mark.parametrize('width', [1440])
def test_conflict_support_ring_loads_beside_enrichment_coverage(live_app, store, page, request, width):
    first = store.tracks.upsert_track('pie-first', 'First', 'Artist', None, 200)
    second = store.tracks.upsert_track('pie-second', 'Second', 'Artist', None, 200)
    store.tracks.set_track_genre(first, 'Rock')
    for track in (first, second):
        store.enrichment.upsert_conflict(track, 'genre',
            [{'provider': 'musicbrainz', 'value': 'Rock'},
             {'provider': 'discogs', 'value': 'Pop'}], now=1)
    page.set_viewport_size({'width': width, 'height': 900})
    page.goto(f'{live_app}/enrich')
    evidence = page.get_by_role('heading', name='Song details awaiting review').locator('..')
    expect(evidence.locator('.enrich-support-ring')).to_be_visible()
    expect(evidence.get_by_text('One source agrees', exact=True)).to_be_visible()
    expect(evidence.get_by_text('Song detail is missing', exact=True)).to_be_visible()
    expect(evidence.locator('.enrich-support-item strong')).to_have_text(['0%', '50%', '50%', '0%'])
    expect(evidence.get_by_text('For each of these', exact=False)).to_have_count(0)
    baselines = evidence.locator('.enrich-support-item').evaluate_all('''rows => rows.map(row =>
      [...row.querySelectorAll('span, strong')].map(cell => {
        const marker = document.createElement('span');
        marker.style.cssText = 'display:inline-block;width:0;height:0;vertical-align:baseline';
        cell.append(marker);
        const y = marker.getBoundingClientRect().y;
        marker.remove();
        return y;
      }))''')
    assert all(max(row) - min(row) < 1 for row in baselines), baselines
    page.screenshot(path=Path(request.config.getoption('output')) / f'enrichment-conflict-ring-{width}.png', full_page=True)


def test_provider_rates_keep_each_period_denominator(live_app, store, page, request, monkeypatch):
    row = dict(provider='musicbrainz', checked=400, offered=290, used=80,
               run_checked=20, run_offered=12, run_used=4,
               offer_pct=72.5, run_offer_pct=60., win_pct=50., run_win_pct=40.)
    monkeypatch.setattr(store.enrichment_reports, 'provider_outcomes', lambda **_: {
        'providers': [row], 'wins': 160, 'run_wins': 10, 'has_prior': True,
        'total': 500, 'run_total': 25, 'run_id': 'repeat'})
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(f'{live_app}/enrich')
    provider = page.locator('.enrich-provider-row[data-provider="musicbrainz"]')
    expect(provider.locator('.enrich-provider-count')).to_have_text(['290 / 400', '12 / 20', '80 / 160', '4 / 10'])
    expect(provider.locator('.enrich-provider-pct')).to_have_text(['72.5%', '60%', '50%', '40%'])
    assert provider.locator('.enrich-provider-bar i').evaluate_all(
        'bars => bars.map(el => parseFloat(el.style.width))') == [72.5, 60, 50, 40]
    provider.screenshot(path=Path(request.config.getoption('output')) / 'provider-periods.png', animations='disabled')


def test_enrichment_runs_are_distinct_in_desktop_chart(live_app, store, page, request):
    first = store.tracks.upsert_track('run-first', 'First', 'Artist', None, 200)
    second = store.tracks.upsert_track('run-second', 'Second', 'Artist', None, 200)
    recordings = [store.tracks.catalog_subject(entry)['recording_id'] for entry in (first, second)]
    store.enrichment_queue.mark_recordings_enriched(recordings[:1], now=1000.)
    store.enrichment_queue.mark_recordings_enriched(recordings[1:], now=1010.)
    store.enrichment_queue.finish_run()
    store.enrichment_queue.mark_recordings_enriched(recordings[:1], now=1100.)
    store.enrichment_queue.mark_recordings_enriched(recordings[1:], now=1110.)
    store.enrichment_queue.finish_run()
    store.enrichment_queue.mark_recordings_enriched(recordings[:1], now=1200.)

    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(f'{live_app}/enrich')
    coverage = page.get_by_role('region', name='Enrichment coverage')
    chart = coverage.get_by_role('region', name='Enrichment run chart')
    expect(page.get_by_text('Checked at least once')).to_be_visible()
    expect(chart.locator('.enrich-first-series')).to_have_attribute('aria-label', 'First checks: 2 tracks')
    assert chart.locator('.enrich-repeat-series').last.get_attribute('aria-label').endswith('1 track checked again')
    expect(chart.locator('svg')).to_have_count(1)
    expect(chart.get_by_role('combobox', name='View')).to_have_count(0)
    expect(chart.get_by_text('Tracks checked · logarithmic scale')).to_be_visible()
    expect(chart.get_by_text('Dates · spacing expanded around runs')).to_be_visible()
    expect(chart.locator('.enrich-first-line')).to_have_count(1)
    expect(chart.locator('.enrich-repeat-series .enrich-run-line')).to_have_count(2)
    expect(chart.locator('.enrich-run-dot')).to_have_count(3)
    titles = chart.locator('.enrich-repeat-series title').all_text_contents()
    assert ': 2 tracks' in titles[0] and ': 1 track' in titles[1]
    expect(chart.locator('.enrich-run-label')).to_have_count(0)
    chart.locator('.enrich-repeat-series .enrich-run-dot').last.hover()
    expect(chart.locator('.enrich-run-readout:visible')).to_contain_text('Latest run · 1 track')
    page.mouse.move(0, 0)
    chart.locator('.enrich-repeat-series').first.focus()
    expect(chart.locator('.enrich-repeat-series').first).to_be_focused()
    expect(chart.locator('.enrich-run-readout:visible')).to_contain_text('Re-enrichment · 2 tracks')
    colors = chart.locator('.enrich-repeat-series .enrich-run-dot').evaluate_all(
        '(dots) => dots.map(dot => getComputedStyle(dot).fill)')
    assert len(set(colors)) == 2
    page.screenshot(path=Path(request.config.getoption('output')) / 'enrichment-runs.png', full_page=True)


def test_fifteen_runs_show_date_and_count_when_inspecting_each_line(live_app, store, page, request):
    recordings = []
    for index in range(60):
        entry = store.tracks.upsert_track(f'density-{index}', f'Song {index}', 'Artist', None, 200)
        recordings.append(store.tracks.catalog_subject(entry)['recording_id'])
    for run in range(15):
        selected = recordings if run == 0 else recordings[:3 + run]
        started = 1_795_600_000. + run * 3600
        if run == 0:
            store.enrichment_queue.mark_recordings_enriched(selected, now=started)
        else:
            halfway = len(selected) // 2
            store.enrichment_queue.mark_recordings_enriched(selected[:halfway], now=started)
            store.enrichment_queue.mark_recordings_enriched(selected[halfway:], now=started + 600)
        store.enrichment_queue.finish_run()
    page.set_viewport_size({'width': 1440, 'height': 1050})
    page.goto(f'{live_app}/enrich')
    chart = page.get_by_role('region', name='Enrichment run chart')
    assert chart.locator('.enrich-repeat-series').last.get_attribute('aria-label').endswith('17 tracks checked again')
    expect(chart.locator('svg')).to_have_count(1)
    expect(chart.get_by_role('combobox', name='View')).to_have_count(0)
    expect(chart.locator('.enrich-run-dot')).to_have_count(15)
    expect(chart.locator('.enrich-repeat-series .enrich-run-line')).to_have_count(14)
    details = chart.locator('.enrich-repeat-series title').all_text_contents()
    assert len(details) == 14
    assert all('Nov' in title and '2026' in title and 'tracks' in title for title in details)
    expect(chart.locator('.enrich-run-label, .enrich-run-leader')).to_have_count(0)
    expect(chart.locator('.enrich-run-readout:visible')).to_contain_text('Latest run · 17 tracks')
    chart.scroll_into_view_if_needed()
    repeats = chart.locator('.enrich-repeat-series')
    for index in range(14):
        run = repeats.nth(index)
        # Inspect beside the dot, outside the old thin path/native-title target.
        dot = run.locator('.enrich-run-dot').bounding_box()
        page.mouse.move(dot['x'] + dot['width'] / 2 + 8, dot['y'] + dot['height'] / 2)
        readout = chart.locator('.enrich-run-readout:visible')
        expect(readout).to_contain_text(f'{4 + index} tracks')
        expect(readout.locator('.enrich-run-dates')).to_contain_text('Nov')
        expect(run).to_have_class('enrich-series enrich-repeat-series is-active')
    page.screenshot(path=Path(request.config.getoption('output')) / 'enrichment-runs-fifteen-hover.png', full_page=True)
    # End pointer inspection before testing keyboard focus. SVG focus can scroll
    # the chart beneath a stationary pointer and select another hovered run.
    page.mouse.move(0, 0)
    for index in range(14):
        repeats.nth(index).focus()
        expect(repeats.nth(index)).to_be_focused()
        expect(chart.locator('.enrich-run-readout:visible')).to_contain_text(f'{4 + index} tracks')
    chart.locator('.enrich-first-series').focus()
    expect(chart.locator('.enrich-run-readout:visible')).to_contain_text('First checks · 60 tracks')
    expect(chart.locator('.enrich-run-readout:visible .enrich-run-dates')).to_contain_text('Nov')
    repeats.last.focus()
    expect(chart.locator('.enrich-first-series .enrich-run-dot')).to_have_count(1)
    expect(page.get_by_text('Checked at least once')).to_be_visible()
    page.screenshot(path=Path(request.config.getoption('output')) / 'enrichment-runs-fifteen.png', full_page=True)
    repeats.first.focus()
    expect(repeats.first).to_be_focused()
    focused_id = repeats.first.get_attribute('id')
    page.evaluate("() => htmx.ajax('GET', '/enrich/stats', {target: '#enrich-stats', swap: 'innerHTML'})")
    assert chart.locator('.enrich-repeat-series').last.get_attribute('aria-label').endswith('17 tracks checked again')
    expect(chart.locator('.enrich-repeat-series .enrich-run-line')).to_have_count(14)
    assert chart.locator('.enrich-repeat-series').first.get_attribute('id') == focused_id
    expect(chart.locator('.enrich-repeat-series').first).to_be_focused()
    expect(chart.locator('.enrich-run-readout:visible')).to_contain_text('Re-enrichment · 4 tracks')
