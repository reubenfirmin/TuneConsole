"""Keep the original failing assertions while capturing scroll causality."""
import json
from pathlib import Path

from playwright.sync_api import expect
import pytest

from tests.browser.test_artist_album_browser import (
    live_artist_app,
    test_one_unsave_removes_both_accounts_in_place_without_a_dialog as exercise_original,
)

pytestmark = pytest.mark.browser


@pytest.mark.parametrize(('path', 'width'), [
    ('/albums?view=saved', 1440), ('/artist?name=Artist%20X', 1920),
])
def test_original_scroll_assertions_with_event_evidence(live_artist_app, page, request, path, width):
    page.add_init_script('''
        window.unsaveScrollEvents = [];
        const note = (kind, extra = {}) => {
            window.unsaveScrollEvents.push({kind, at: performance.now(), scroll: scrollY,
                animations: document.getAnimations().map(animation => ({
                    state: animation.playState, current: animation.currentTime,
                    target: animation.effect?.target?.className,
                    end: animation.effect?.getComputedTiming().endTime,
                })), ...extra});
        };
        window.addEventListener('scroll', () => note('scroll'), {passive: true});
        for (const kind of ['pointerdown', 'pointerup', 'click']) {
            document.addEventListener(kind, event => note(kind, {
                target: event.target.closest('button')?.textContent?.trim(),
                clientY: event.clientY,
                buttonTop: event.target.closest('button')?.getBoundingClientRect().top,
            }), true);
        }
        const fetchBefore = window.fetch;
        window.fetch = async (...args) => {
            note('fetch', {url: String(args[0])});
            const result = await fetchBefore(...args);
            note('response', {url: String(args[0]), status: result.status});
            return result;
        };
    ''')
    report = Path(request.config.getoption('output'))
    report.mkdir(parents=True, exist_ok=True)
    label = f'{width}-' + ('albums' if path.startswith('/albums') else 'artist')
    try:
        exercise_original(live_artist_app, page, request, path, width)
    finally:
        (report / f'{label}-scroll.json').write_text(json.dumps(
            page.evaluate('window.unsaveScrollEvents'), indent=2) + '\n')
        page.screenshot(path=report / f'{label}-final.png', full_page=True)


@pytest.mark.parametrize('submit_action', ['block', 'unsave'])
def test_click_without_unsave_handler_records_browser_scroll(live_artist_app, page, request, submit_action):
    """Counterfactual: keep the button click but prevent the application action."""
    app = live_artist_app
    for owner in app['clients']:
        app['store'].collection.add_saved_album(
            {'browse': 'MPREb_x', 'title': 'The Album', 'artist': 'Artist X'},
            account_id=owner)
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(app['base'] + '/albums?view=saved')
    action = page.get_by_role('button', name='Unsave', exact=True)
    expect(action).to_be_visible()
    page.evaluate('''block => {
        window.counterfactualEvents = [];
        const note = event => counterfactualEvents.push({
            kind: event.type, at: performance.now(), scroll: scrollY,
            target: event.target.closest?.('button')?.textContent?.trim()});
        for (const kind of ['pointerdown', 'focus', 'click', 'scroll', 'scrollend'])
            window.addEventListener(kind, note, true);
        for (const [object, name] of [[window, 'scrollTo'], [window, 'scrollBy'],
                [Element.prototype, 'scrollIntoView'], [HTMLElement.prototype, 'focus']]) {
            const original = object[name];
            object[name] = function (...args) {
                counterfactualEvents.push({kind: name, at: performance.now(),
                    scroll: scrollY, stack: new Error().stack});
                return original.apply(this, args);
            };
        }
        window.addEventListener('pointerdown', () => {
            const end = performance.now() + 1000;
            const sample = () => {
                const action = document.querySelector('[data-album-library] button');
                const rect = action.getBoundingClientRect();
                counterfactualEvents.push({kind: 'frame', at: performance.now(), scroll: scrollY,
                    top: rect.top, height: rect.height, documentTop: rect.top + scrollY,
                    active: document.activeElement?.outerHTML.slice(0, 300),
                    bodyHeight: document.body.scrollHeight});
                if (performance.now() < end) requestAnimationFrame(sample);
            };
            requestAnimationFrame(sample);
        }, {capture: true, once: true});
        document.addEventListener('submit', event => {
            note(event);
            if (block) {
                event.preventDefault();
                event.stopImmediatePropagation();
            }
        }, true);
        document.body.style.minHeight = '1800px';
        window.scrollTo({top: 100, behavior: 'instant'});
    }''', submit_action == 'block')
    if submit_action == 'unsave':
        app['clients'][app['iid']].release.clear()
    action.click()
    # Observe the native scroll's completion without changing motion or the
    # application. This is diagnostic sampling, not a timed acceptance target.
    page.wait_for_timeout(1000)
    if submit_action == 'block':
        expect(action).to_be_enabled()
        assert all(not remote.rated for remote in app['clients'].values())
    else:
        assert app['clients'][app['iid']].entered.wait(10)
        expect(page.get_by_role('button', name='Save', exact=True)).to_be_disabled()
    assert len(app['store'].collection.saved_album_owners('MPREb_x')['MPREb_x']) == 2
    report = Path(request.config.getoption('output'))
    report.mkdir(parents=True, exist_ok=True)
    (report / f'counterfactual-{submit_action}.json').write_text(json.dumps({
        'events': page.evaluate('window.counterfactualEvents'),
        'final_scroll': page.evaluate('scrollY'),
        'writes': {str(owner): remote.rated for owner, remote in app['clients'].items()},
    }, indent=2) + '\n')
    app['clients'][app['iid']].release.set()
