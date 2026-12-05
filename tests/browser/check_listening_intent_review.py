"""Independent rendered check using independently read retained listening totals."""
import hashlib
import json
from pathlib import Path

from playwright.sync_api import expect

from yt_playlist.rec import choice_evidence


def test_retained_intent_totals_are_readable_through_the_normal_taste_entry(live_app, store, page, request):
    observation = json.loads(Path('/tmp/tuneconsole-root-review-2005-native-intent-20261204.json').read_text())
    # Only the detached report is carried over. The running app owns a normal,
    # isolated synthetic Store; this is not an actual-library workspace.
    report = choice_evidence.compile_report(store, 1.)
    report['intent'] = observation['intent']
    store.rec_proposals.put_proposals('listening_choices', report, 1.)
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/playlists')
    page.get_by_role('button', name='Tools', exact=True).click()
    expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
    expect(page.get_by_role('link', name='Taste model', exact=True)).to_be_visible()
    page.screenshot(path=output / 'intent-tools-entry.png')
    page.get_by_role('link', name='Taste model', exact=True).click()
    with page.expect_response('**/taste/panels/generated') as loaded:
        page.get_by_role('tab', name='Listening choices', exact=True).click()
    assert loaded.value.ok
    section = page.get_by_role('region', name='Recorded listening choices')
    table = section.get_by_role('table')
    expect(table.locator('thead th')).to_have_text(['Music', 'Play/save requests', 'Played', 'Songs liked'])
    expect(table.locator('tbody th')).to_have_text(['Albums', 'Mix tapes', 'On Air', 'Search'])
    expected = [['5', '5', '0'], ['63', '40', '5'], ['164', '98', '7'], ['0', '0', '0']]
    assert [[str(row[key]) for key in ('chosen', 'played', 'liked')]
            for row in observation['intent']['rows'].values()] == expected
    for row, values in zip(table.locator('tbody tr').all(), expected):
        expect(row.locator('td')).to_have_text(values)
    expect(section.locator('.section-note')).to_have_text('Oct 24, 2026 – Dec 04, 2026')
    expect(section.locator('details, a')).to_have_count(0)
    for removed in ('These are separate counts', 'How much of the selected music played?',
                    'How past choices are checked', 'Recent choices have more influence',
                    'Which music groups appear on Home?', 'Explore music groups'):
        assert removed not in page.locator('.taste-generated').inner_text()
    captures = []
    for width, height in ((1440, 1000), (1024, 900), (1920, 1080)):
        page.set_viewport_size({'width': width, 'height': height})
        page.evaluate('scrollTo(0, 0)')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.screenshot(path=output / f'intent-page-{width}.png', full_page=True)
        section.screenshot(path=output / f'intent-table-{width}.png')
        captures.append({'width': width, 'height': height,
                         'table_text': table.inner_text(), 'bounds': table.bounding_box()})
    css = page.request.get(live_app + '/static/app-styles.css')
    digest = hashlib.sha256(css.body()).hexdigest()
    assert digest == hashlib.sha256(Path('src/yt_playlist/web/static/app-styles.css').read_bytes()).hexdigest()
    assert not errors
    (output / 'intent-rendered-review.json').write_text(json.dumps({
        'dataset': 'Detached read-only native intent report in an isolated synthetic Store',
        'observed_utc': observation['observed_utc'], 'browser': page.context.browser.version,
        'source_files': observation['source_files'], 'served_css_sha256': digest,
        'entry': 'Playlists > settled Tools > Taste model > Listening choices',
        'captures': captures, 'page_errors': errors}, indent=2) + '\n')
