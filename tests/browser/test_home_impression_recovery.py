"""Exercise impression recovery in a real browser without changing page content."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import expect


@pytest.fixture(params=('discovery', 'story'))
def exposure(page, request):
    page.set_viewport_size({'width': 1200, 'height': 900})
    page.clock.install()
    attributes = ('data-discovery-kind="track" data-discovery-id="track-1" data-discovery-offer="home-discover:1"'
                  if request.param == 'discovery' else 'data-story-subject="artist:Example"')
    markup = f'<main id="home"><div id="tile" {attributes} style="width:300px;height:200px">Music</div></main>'
    page.route('https://exposure.test/', lambda route: route.fulfill(content_type='text/html', body=markup))
    state = SimpleNamespace(attempts=[], fail=True, mode='http', held=None, hold=False)
    endpoint = ('/discovery/impressions' if request.param == 'discovery'
                else '/home/into-recently/impressions')

    def respond(route):
        state.attempts.append(route.request.post_data_json)
        if state.hold:
            state.held = route
        elif not state.fail:
            route.fulfill(status=204)
        elif state.mode == 'network':
            route.abort('connectionfailed')
        else:
            route.fulfill(status=503)

    page.route('**' + endpoint, respond)
    page.goto('https://exposure.test/')
    page.add_script_tag(path=Path('src/yt_playlist/web/static/home-discovery.js'))
    page.evaluate('syncDiscoveryExposure()')
    page.wait_for_function('discoveryExposure?.timers.size > 0', polling=20)
    state.page, state.endpoint = page, endpoint
    return state


def fail_first(exposure):
    page = exposure.page
    with page.expect_request('**' + exposure.endpoint):
        page.clock.fast_forward(1000)
    page.wait_for_function('discoveryExposure.retries.size > 0', polling=20)
    assert len(exposure.attempts) == 1


@pytest.mark.parametrize('failure', ('http', 'network'))
def test_visible_impression_retries_once_then_remains_acknowledged(exposure, failure):
    exposure.mode = failure
    fail_first(exposure)
    exposure.fail = False
    exposure.page.clock.fast_forward(2500)
    exposure.page.wait_for_function('discoveryExposure.retries.size === 0', polling=20)
    assert len(exposure.attempts) == 2
    assert exposure.attempts[0] == exposure.attempts[1]
    exposure.page.clock.fast_forward(35000)
    assert len(exposure.attempts) == 2


def test_hidden_document_cancels_retry_and_return_requires_a_new_dwell(exposure):
    fail_first(exposure)
    page = exposure.page
    page.evaluate('''() => {
      Object.defineProperty(document, 'hidden', {configurable: true, get: () => true});
      document.dispatchEvent(new Event('visibilitychange'));
    }''')
    exposure.fail = False
    page.clock.fast_forward(35000)
    assert len(exposure.attempts) == 1
    page.evaluate('''() => {
      Object.defineProperty(document, 'hidden', {configurable: true, get: () => false});
      document.dispatchEvent(new Event('visibilitychange'));
    }''')
    page.wait_for_function('discoveryExposure.timers.size > 0', polling=20)
    page.clock.fast_forward(500)
    assert len(exposure.attempts) == 1
    page.clock.fast_forward(1000)
    page.wait_for_function('discoveryExposure.retries.size === 0', polling=20)
    assert len(exposure.attempts) == 2


def test_leaving_the_viewport_cancels_retry_until_a_new_dwell(exposure):
    fail_first(exposure)
    page = exposure.page
    page.locator('#tile').evaluate("tile => tile.style.display = 'none'")
    page.wait_for_function('discoveryExposure.visible.size === 0', polling=20)
    exposure.fail = False
    page.clock.fast_forward(35000)
    assert len(exposure.attempts) == 1
    page.locator('#tile').evaluate("tile => tile.style.display = ''")
    page.wait_for_function('discoveryExposure.timers.size > 0', polling=20)
    page.clock.fast_forward(500)
    assert len(exposure.attempts) == 1
    page.clock.fast_forward(1000)
    page.wait_for_function('discoveryExposure.retries.size === 0', polling=20)
    assert len(exposure.attempts) == 2


def test_fragment_replacement_retries_the_still_visible_subject(exposure):
    page = exposure.page
    exposure.hold = True
    with page.expect_request('**' + exposure.endpoint):
        page.clock.fast_forward(1000)
    page.wait_for_function('discoveryExposure.seen.size > 0', polling=20)
    assert exposure.held is not None
    page.locator('#tile').evaluate('tile => tile.replaceWith(tile.cloneNode(true))')
    page.evaluate("document.dispatchEvent(new Event('htmx:afterSettle'))")
    page.wait_for_function('''() => discoveryExposure.visible.has(document.getElementById('tile'))''', polling=20)
    exposure.hold, exposure.fail = False, False
    exposure.held.fulfill(status=503)
    page.wait_for_function('discoveryExposure.retries.size > 0', polling=20)
    page.clock.fast_forward(2500)
    page.wait_for_function('discoveryExposure.retries.size === 0', polling=20)
    assert len(exposure.attempts) == 2
    assert exposure.attempts[0] == exposure.attempts[1]


def test_leaving_home_cancels_pending_retry(exposure):
    fail_first(exposure)
    exposure.page.evaluate('''document.dispatchEvent(new CustomEvent('htmx:beforeCleanupElement', {
      detail: {elt: document.getElementById('home')}
    }))''')
    exposure.page.clock.fast_forward(35000)
    assert len(exposure.attempts) == 1


@pytest.mark.parametrize('concealment', ('preparing', 'visibility', 'opacity', 'display'))
def test_css_hidden_ancestor_requires_a_fresh_visible_dwell(exposure, concealment):
    page = exposure.page
    exposure.fail = False
    if concealment == 'preparing':
        page.add_style_tag(path=Path('src/yt_playlist/web/static/app-styles.css'))
    page.locator('#home').evaluate('''(home, concealment) => {
      if (concealment === 'preparing') home.classList.add('radio-session', 'is-preparing');
      else home.style[concealment] = {visibility: 'hidden', opacity: '0', display: 'none'}[concealment];
    }''', concealment)
    page.clock.fast_forward(1500)
    assert exposure.attempts == []
    page.locator('#home').evaluate('''home => {
      home.classList.remove('is-preparing');
      home.style.visibility = '';
      home.style.opacity = '';
      home.style.display = '';
    }''')
    page.wait_for_function('discoveryExposure.timers.size > 0', polling=20)
    page.clock.fast_forward(500)
    assert exposure.attempts == []
    with page.expect_response('**' + exposure.endpoint):
        page.clock.fast_forward(500)
    page.wait_for_function('discoveryExposure.seen.size > 0', polling=20)
    assert len(exposure.attempts) == 1


def test_css_visibility_interrupts_an_incomplete_dwell(exposure):
    page = exposure.page
    exposure.fail = False
    page.clock.fast_forward(300)
    page.locator('#home').evaluate("home => home.style.visibility = 'hidden'")
    page.clock.fast_forward(200)
    page.locator('#home').evaluate("home => home.style.visibility = ''")
    page.wait_for_function('discoveryExposure.timers.size > 0', polling=20)
    page.clock.fast_forward(500)
    assert exposure.attempts == []
    with page.expect_response('**' + exposure.endpoint):
        page.clock.fast_forward(500)
    page.wait_for_function('discoveryExposure.seen.size > 0', polling=20)
    assert len(exposure.attempts) == 1


def test_ancestor_fade_reveals_without_another_dom_mutation(exposure):
    page = exposure.page
    exposure.fail = False
    page.add_style_tag(content='body { transition: opacity .08s linear; }')
    ancestor = page.locator('body')
    ancestor.evaluate("ancestor => ancestor.style.opacity = '0'")
    expect(ancestor).to_have_css('opacity', '0')
    page.clock.fast_forward(1000)
    assert exposure.attempts == []
    ancestor.evaluate("ancestor => ancestor.style.opacity = '1'")
    expect(ancestor).to_have_css('opacity', '1')
    page.wait_for_function('discoveryExposure.timers.size > 0', polling=20)
    page.clock.fast_forward(500)
    assert exposure.attempts == []
    with page.expect_response('**' + exposure.endpoint):
        page.clock.fast_forward(500)
    page.wait_for_function('discoveryExposure.seen.size > 0', polling=20)
    assert len(exposure.attempts) == 1
