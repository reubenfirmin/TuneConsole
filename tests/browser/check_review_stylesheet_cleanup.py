"""Independent, hash-bound review evidence for the #1913 cleanup."""
import json
from hashlib import sha256
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.style_support import STYLESHEET


HISTORY = Path('/tmp/tuneconsole-1913-cleanup')
BEFORE_SHA256 = '8de9dc5aa066b1060a79145df94d035472f5209c2fcc7eae75d777b54a40c1c5'
pytestmark = pytest.mark.browser


def test_browser_parsed_cleanup_inventory(page, pytestconfig):
    """Reparse the real old source; distinguish later features in the current tree."""
    before = (HISTORY / 'before.css').read_bytes()
    assert sha256(before).hexdigest() == BEFORE_SHA256
    historical = json.loads((HISTORY / 'effective-rules.json').read_text())
    assert historical[0]['effective'] == historical[1]['effective']
    sources = [before.decode(), STYLESHEET.read_text()]
    inventories = page.evaluate(r'''sources => sources.map(source => {
      const sheet = new CSSStyleSheet(); sheet.replaceSync(source);
      const effective = {}, counts = {}, motions = [];
      function walk(rules, context = []) {
        for (const rule of rules) {
          if (rule.type === CSSRule.STYLE_RULE
              && !/^\.recap-(hero|play|empty)/.test(rule.selectorText)) {
            const key = JSON.stringify([context, rule.selectorText]);
            counts[key] = (counts[key] || 0) + 1;
            effective[key] ||= {};
            for (const property of rule.style) {
              if (/^--reel-(hero-shadow|aura-shadow|hero-cta)$/.test(property)) continue;
              effective[key][property] = [rule.style.getPropertyValue(property),
                                         rule.style.getPropertyPriority(property)];
            }
          }
          if (rule.type === CSSRule.KEYFRAMES_RULE) motions.push(rule.cssText);
          if (rule.cssRules) walk(rule.cssRules,
            [...context, rule.cssText.slice(0, rule.cssText.indexOf('{')).trim()]);
        }
      }
      walk(sheet.cssRules);
      return {effective, repeated: Object.entries(counts).filter(([, n]) => n > 1), motions};
    })''', sources)
    assert inventories[0]['effective'] == historical[0]['effective']
    assert inventories[0]['repeated'] == historical[0]['repeated']
    assert inventories[1]['repeated'] == [['[[],":root"]', 2]]
    assert inventories[0]['motions'] == inventories[1]['motions']
    assert '[[],".reel"]' in inventories[1]['effective']
    assert not any('recap-gallery' in key for key in inventories[1]['effective'])
    old, current = (inventory['effective'] for inventory in inventories)
    differences = {key: {'before': old.get(key), 'current': current.get(key)}
                   for key in sorted(old.keys() | current.keys())
                   if old.get(key) != current.get(key)}
    output = Path(pytestconfig.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    (output / 'current-inventory.json').write_text(json.dumps({
        'before_sha256': BEFORE_SHA256,
        'current_sha256': sha256(STYLESHEET.read_bytes()).hexdigest(),
        'historical_effective_rules_equal': True,
        'inventories': inventories, 'later_differences': differences}, indent=2))


@pytest.mark.parametrize('width', [1024, 1440])
def test_home_controls_preserve_historical_render(
        page, live_app, store, unlocked_home_controls, width, pytestconfig):
    from tests.browser.test_home_vibe_browser import prepare_controls

    prepare_controls(store)
    reference = (HISTORY / 'before.css').read_bytes()
    assert sha256(reference).hexdigest() == BEFORE_SHA256
    current = STYLESHEET.read_bytes()
    receipts = []

    def record(response):
        if '/static/app-styles.css' in response.url:
            receipts.append({'status': response.status,
                             'sha256': sha256(response.body()).hexdigest()})

    page.on('response', record)
    page.route('https://**', lambda route: route.abort())
    page.set_viewport_size({'width': width, 'height': 1000})
    page.goto(live_app + '/')
    page.get_by_role('button', name='Tune these mixes', exact=True).click()
    dialog = page.locator('.fp-dialog[open]')
    expect(dialog).to_be_visible()
    output = Path(pytestconfig.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    # Freeze only the evidence capture. Motion definitions are checked separately.
    page.add_style_tag(content='*, *::before, *::after { animation: none !important; transition: none !important; }')
    for tab in ('Vibe', 'Genre focus', 'Nerd out'):
        page.get_by_role('tab', name=tab, exact=True).click()
        differences = page.evaluate('''async reference => {
          await document.fonts.ready;
          const sheet = [...document.styleSheets].find(s => s.href?.includes('/app-styles.css'));
          const elements = [...document.querySelectorAll('.fp-dialog, .fp-dialog *')]
            .filter(el => el.getClientRects().length && !el.closest('script, style'));
          const capture = () => elements.map(el => ['', '::before', '::after'].map(pseudo => {
            const computed = getComputedStyle(el, pseudo || null);
            return Object.fromEntries([...computed]
              .filter(key => !/^--reel-(hero-shadow|aura-shadow|hero-cta)$/.test(key))
              .map(key => [key, computed.getPropertyValue(key)]));
          }));
          const before = document.createElement('style'); before.textContent = reference;
          sheet.disabled = true; document.head.append(before);
          await document.fonts.ready;
          const old = capture(); before.remove(); sheet.disabled = false;
          await document.fonts.ready;
          const current = capture(), differences = [];
          old.forEach((pseudos, i) => pseudos.forEach((style, p) => {
            for (const key of Object.keys(style)) if (style[key] !== current[i][p][key])
              differences.push({element: elements[i].outerHTML.slice(0, 160),
                pseudo: p, property: key, before: style[key], current: current[i][p][key]});
          }));
          return differences;
        }''', reference.decode())
        name = f'home-{width}-{tab.lower().replace(" ", "-")}'
        (output / (name + '.json')).write_text(json.dumps(differences, indent=2))
        page.screenshot(path=output / (name + '.png'), full_page=True)
        assert not differences, json.dumps(differences[:12], indent=2)
    page.keyboard.press('Escape')
    expect(dialog).not_to_be_visible()
    assert sha256(STYLESHEET.read_bytes()).hexdigest() == sha256(current).hexdigest()
    assert receipts and all(receipt == {'status': 200, 'sha256': sha256(current).hexdigest()}
                            for receipt in receipts)
    (output / f'home-{width}-served.json').write_text(json.dumps(receipts, indent=2))
