"""Check the compact Listening choices chart on a private library snapshot."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import platform
import socket

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.audio_model_support import enable_models
from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core.store import Store
from yt_playlist.library.taste_reading_composition import readings
from yt_playlist.rec import group_learning, group_viz, taste_display
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_compact_listening_choices_actual(page, monkeypatch):
    report = {'captures': [], 'assets': {}, 'python': platform.python_version(),
              'chromium': page.context.browser.version,
              'entry_point': 'Setup > settled Tools menu > Taste model > Listening choices'}
    report['group_formatter_sha256'] = hashlib.sha256(Path(taste_display.__file__).read_bytes()).hexdigest()
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    enable_models(monkeypatch)
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = report['managed_library']['created_at']
        head = group_viz.prepared(store)
        scoped_sizes = dict(store.conn.execute('''
            SELECT g.external_key,count(*) FROM taste_groups g
            JOIN group_members m ON m.group_id=g.id
            JOIN recordings r ON r.id=m.recording_id
            WHERE g.current_definition IS NOT NULL AND r.redirect_recording_id IS NULL
              AND (r.has_saved_source OR r.has_eligible_listen OR r.in_collection_album)
            GROUP BY g.id'''))
        assert scoped_sizes == {group['group_id']: group['size'] for group in head['groups']}
        outside = store.conn.execute('''
            SELECT r.id,r.identity_key,v.vibe,v.score,g.external_key
            FROM recordings r JOIN recording_vibes v ON v.recording_id=r.id
            LEFT JOIN group_members m ON m.recording_id=r.id
            LEFT JOIN taste_groups g ON g.id=m.group_id
            WHERE r.redirect_recording_id IS NULL AND NOT
              (r.has_saved_source OR r.has_eligible_listen OR r.in_collection_album)
            ORDER BY m.group_id IS NULL,r.id LIMIT 1''').fetchone()
        assert outside is not None
        report['library_scope'] = {'all_group_sizes_independently_recounted': scoped_sizes,
                                   'scored_recording_outside_library': list(outside)}
        app = create_app(store, dict, now_fn=lambda: now, background_work=False)
        # Keep the snapshot's recording identities stable while reconciling every row.
        monkeypatch.setattr(app.state.local_music, 'schedule_identification', lambda **kwargs: None)
        report['controlled_background'] = 'Automatic preparation and local-file identification disabled; real saved groups and choice evidence retained.'
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1100})
                page.goto(f'http://127.0.0.1:{port}/setup', timeout=90000)
                page.get_by_role('button', name='Tools', exact=True).click()
                expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
                link = page.locator('.tools-pop a[href="/taste"]')
                expect(link).to_be_visible()
                page.screenshot(path=report_file('listening-choices-tools-menu.png'), full_page=True)
                link.click()
                expect(page.get_by_role('heading', name='Taste Model', exact=True)).to_be_visible()
                page.get_by_role('tab', name='Listening choices', exact=True).click()
                section = page.locator('[aria-labelledby="generation-learning-title"]')
                expect(section.get_by_role('table', name='Music groups and mix choices')).to_be_visible(timeout=90000)
                report['asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
                for name in ('app-styles.css', 'visualization-tooltips.js'):
                    response = page.request.get(f'http://127.0.0.1:{port}/static/{name}')
                    assert response.status == 200
                    digest = hashlib.sha256(response.body()).hexdigest()
                    assert digest == hashlib.sha256((Path('src/yt_playlist/web/static') / name).read_bytes()).hexdigest()
                    report['assets'][name] = digest
                # Compare the rendered result with the same post-navigation reading. Normal
                # navigation can prepare Home offers on this isolated copy of the library.
                choices = readings(store).mix_choices(now)
                state = group_learning.current_state(store, head, now)
                report_file('listening-choice-observations.json').write_text(json.dumps(
                    {'now': now, 'groups': head['groups'], 'observations': state['themes']}, indent=2) + '\n')
                facts = {row['group_id']: row for row in state['rows']}
                expected = sorted((row for row in choices['rows'] if row['has_evidence']),
                                  key=lambda row: -row['estimate'])
                report.update(now=now, choices=choices, learning_rows=state['rows'],
                              parameters=state['parameters'], scoped_group_count=len(head['groups']))
                assert choices['adaptive'] and expected
                rows = section.locator('.choice-chart-row')
                expect(rows).to_have_count(len(expected))
                actual = rows.evaluate_all('''nodes => nodes.map(row => ({
                    id:row.dataset.group, tip:JSON.parse(row.dataset.tip),
                    label:row.querySelector('.choice-group-head > strong').innerText,
                    accessible_name:row.querySelector('.choice-estimate').getAttribute('aria-label')
                }))''')
                assert [row['id'] for row in actual] == [row['mode_id'] for row in expected]
                for rendered, source in zip(actual, expected):
                    details = {item['l']: item['v'] for item in rendered['tip']['rows']}
                    evidence = facts[source['mode_id']]
                    title = taste_display.group_label(source['profile']['title'])
                    assert rendered['tip']['title'] == title
                    assert rendered['label'] == title
                    assert rendered['accessible_name'].startswith(title + '.')
                    assert rendered['tip']['desc'] == f"{source['profile']['size']:,} tracks · Last {int(choices['window_days'])} days"
                    assert details['Offers'] == f"{evidence['offered']:,}"
                    assert details['Selections'] == f"{evidence['picked']:,}"
                    assert details['Days with responses'] == evidence['days']
                    if evidence['days']:
                        score = evidence['alpha'] / (evidence['alpha'] + evidence['beta']) * 100
                        assert details['Choice score'] == f'{score:.0f}/100'
                        assert details['Estimated range'] == f"{source['low'] * 100:.0f}–{source['high'] * 100:.0f}"
                    else:
                        assert details['Choice score'] == 'No responses yet'
                        assert 'Estimated range' not in details

                chart = section.locator('.choice-chart')
                tip = page.locator('.viz-tip.on')
                longest = max(expected, key=lambda row: len(row['profile']['title']))
                unresponded = next((row for row in expected if not row['days']), None)
                for width, height in ((1440, 1100), (1920, 1080), (1024, 1000)):
                    page.set_viewport_size({'width': width, 'height': height})
                    page.evaluate('document.fonts.ready')
                    page.mouse.move(0, 0)
                    page.locator('body').evaluate('el => document.activeElement?.blur()')
                    chart.evaluate('el => el.scrollTop = 0')
                    page.evaluate('window.scrollTo({top:0, behavior:"instant"})')
                    page.evaluate("() => Promise.all(document.getAnimations().filter(a => Number.isFinite(a.effect?.getComputedTiming().endTime)).map(a => a.finished.catch(() => {})))")
                    page.screenshot(path=report_file(f'listening-choices-complete-page-{width}.png'))
                    section.evaluate("el => el.scrollIntoView({block:'start', behavior:'instant'})")
                    page.evaluate("() => Promise.all(document.getAnimations().filter(a => Number.isFinite(a.effect?.getComputedTiming().endTime)).map(a => a.finished.catch(() => {})))")
                    expect(tip).to_have_count(0)
                    capture = section.evaluate('''el => {
                        const rect = node => { const r=node.getBoundingClientRect();
                            return {x:r.x,y:r.y,width:r.width,height:r.height}; };
                        const rows = Array.from(el.querySelectorAll('.choice-chart-row'));
                        const centers = rows.map(row => Array.from(row.querySelectorAll(
                            '.choice-style, .choice-estimate, .choice-count'), node => {
                                const r=node.getBoundingClientRect(); return r.y+r.height/2;
                            }));
                        const chart = el.querySelector('.choice-chart');
                        return {section:rect(el), chart:rect(chart), row_count:rows.length,
                            nested_scroll:chart.scrollHeight > chart.clientHeight,
                            overflow_y:getComputedStyle(chart).overflowY,
                            row_heights:rows.map(row => row.getBoundingClientRect().height),
                            worst_center_difference:Math.max(...centers.map(values => Math.max(...values)-Math.min(...values))),
                            labels_contained:rows.every(row => {
                                const label=row.querySelector('.choice-style');
                                return label.scrollWidth <= label.clientWidth + 1;
                            }),
                            label_width:rect(rows[0].querySelector('.choice-style')).width,
                            scale:rect(el.querySelector('.choice-scale')),
                            first_plot:rect(rows[0].querySelector('.choice-range')),
                            intro_height:el.querySelector('.choice-chart').getBoundingClientRect().y - el.getBoundingClientRect().y,
                            rows:rows.slice(0,6).map(row => ({
                                text:row.innerText, bounds:rect(row),
                                group:rect(row.querySelector('.choice-group-head')),
                                plot:rect(row.querySelector('.choice-range')),
                                offers:rect(row.querySelector('.choice-offers')),
                                selections:rect(row.querySelector('.choice-selections')),
                                focus_targets:row.querySelectorAll('[tabindex],a,button').length
                            }))};
                    }''')
                    capture.update(width=width, height=height)
                    report['captures'].append(capture)
                    assert not capture['nested_scroll']
                    assert capture['overflow_y'] == 'visible'
                    assert min(capture['row_heights']) >= 56
                    assert sorted(capture['row_heights'])[len(expected) // 2] <= 64
                    assert capture['worst_center_difference'] < 1
                    assert capture['labels_contained']
                    assert capture['label_width'] <= 384
                    assert abs(capture['scale']['x'] - capture['first_plot']['x']) < 1
                    assert abs(capture['scale']['width'] - capture['first_plot']['width']) < 1
                    page.screenshot(path=report_file(f'listening-choices-compact-{width}.png'))
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')

                    rows.first.hover()
                    expect(tip).to_contain_text(actual[0]['tip']['title'])
                    expect(tip).to_contain_text('Days with responses')
                    page.screenshot(path=report_file(f'listening-choices-hover-{width}.png'))
                    page.mouse.move(0, 0)
                    rows.first.locator('.choice-estimate').focus()
                    page.keyboard.press('Tab')
                    expect(tip).to_contain_text(actual[1]['tip']['title'])
                    page.screenshot(path=report_file(f'listening-choices-focus-{width}.png'))
                    page.locator('body').evaluate('el => document.activeElement.blur()')
                    expect(tip).to_have_count(0)
                    chart.locator('.choice-chart-head').hover()
                    page_y = page.evaluate('scrollY')
                    page.mouse.wheel(0, 1000)
                    page.wait_for_function('before => scrollY > before + 100', arg=page_y)
                    assert chart.evaluate('el => el.scrollTop') == 0
                    header = chart.locator('.choice-chart-head')
                    pinned_y = header.evaluate('el => parseFloat(getComputedStyle(el).top)')
                    assert abs(header.bounding_box()['y'] - pinned_y) < 1
                    capture['page_scroll_after_wheel'] = page.evaluate('scrollY')
                    page.screenshot(path=report_file(f'listening-choices-scrolled-{width}.png'))
                    # Tabbing through the complete table must also reveal its final row.
                    page.mouse.move(0, 0)
                    rows.nth(len(expected) - 2).locator('.choice-estimate').focus()
                    page.keyboard.press('Tab')
                    expect(tip).to_contain_text(actual[-1]['tip']['title'])
                    expect(rows.last).to_be_in_viewport(ratio=1)
                    last = rows.last.bounding_box()
                    heading = header.bounding_box()
                    assert last['y'] >= heading['y'] + heading['height']
                    assert last['y'] + last['height'] <= height + 1
                    assert page.evaluate('scrollY > 1000')
                    assert chart.evaluate('el => el.scrollTop') == 0
                    expect(rows).to_have_count(len(expected))
                    page.screenshot(path=report_file(f'listening-choices-last-row-{width}.png'))
                    long_row = chart.locator(f'[data-group="{longest["mode_id"]}"]')
                    long_row.locator('.choice-estimate').focus()
                    expect(long_row).to_be_in_viewport(ratio=1)
                    expect(tip).to_contain_text(taste_display.group_label(longest['profile']['title']))
                    page.screenshot(path=report_file(f'listening-choices-long-label-{width}.png'))
                    if unresponded is not None:
                        quiet_row = chart.locator(f'[data-group="{unresponded["mode_id"]}"]')
                        quiet_row.locator('.choice-estimate').focus()
                        expect(quiet_row).to_be_in_viewport(ratio=1)
                        expect(tip).to_contain_text('No responses yet')
                        expect(quiet_row.locator('.choice-dot, .choice-band')).to_have_count(0)
                        page.screenshot(path=report_file(f'listening-choices-no-responses-{width}.png'))

                report['longest_title'] = longest['profile']['title']
                report['unresponded_rows'] = [row['profile']['title'] for row in expected if not row['days']]
                report['page_errors'] = errors
                report_file('listening-choices-compact.json').write_text(json.dumps(report, indent=2) + '\n')
                assert not errors
