"""Keep the real saved report visible after maintenance and expiry."""
from contextlib import closing
import hashlib
import json
from socket import socket
from time import time

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core.store import Store
from yt_playlist.rec import recurring_choices
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_saved_actual_patterns_remain_visible_after_cleanup_and_expiry(page, monkeypatch):
    report = {'browser': page.context.browser.version}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        saved = recurring_choices.publication(store)
        assert saved is not None
        assert saved['document']['vibe_selections']['choices'] > 0
        clock = [time()]
        monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev2051')
        app = create_app(store, dict, now_fn=lambda: clock[0], background_work=False)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        with socket() as sock:
            sock.bind(('127.0.0.1', 0))
            base = f'http://127.0.0.1:{sock.getsockname()[1]}'
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=sock.getsockname()[1],
                                                  log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(base + '/playlists', timeout=90000)
                page.get_by_role('button', name='Tools', exact=True).click()
                expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
                entry = page.get_by_role('link', name='Taste model', exact=True)
                expect(entry).to_be_visible()
                entry.click()
                with page.expect_response('**/taste/panels/patterns', timeout=90000) as response:
                    page.get_by_role('tab', name='Listening patterns', exact=True).click()
                assert response.value.ok
                panel = page.get_by_role('region', name='Listening patterns', exact=True)
                expect(panel).to_be_visible()
                before = panel.inner_text()
                assert 'Home Vibe choices' in before and 'Songs played' in before
                assert 'No patterns yet.' not in before
                page.evaluate('document.fonts.ready')
                page.screenshot(path=report_file('patterns-before.png'), full_page=True)

                provisional = store.artists.ensure_artist('Independent retention provisional')
                target = store.artists.ensure_artist('Independent retention identified', provider='youtube',
                                                    provider_id='review-retention-channel')
                assert store.artists.ensure_artist('Independent retention identified', provider='youtube',
                    provider_id='review-retention-channel', previous=provisional) == target
                assert store.artists.resolve(provisional) == target
                store.rec_proposals.discard_learned_outputs()
                assert recurring_choices.publication(store) == saved
                clock[0] = saved['document']['expires_at'] + 86400
                page.reload(timeout=90000)
                expect(panel).to_be_visible(timeout=90000)
                after = panel.inner_text()
                assert after == before
                assert recurring_choices.publication(store) == saved
                page.screenshot(path=report_file('patterns-after-cleanup-expiry.png'), full_page=True)
                report.update(entry_point='Playlists > settled Tools > Taste model > Listening patterns',
                    runtime_version='0.0.0.dev2051', publication_id=saved['id'],
                    original_publication_preserved=True, visible_text_unchanged=True,
                    visible_text=after, simulated_expired_at=clock[0],
                    asset_version=page.locator('meta[name="app-asset-version"]').get_attribute('content'))
        assert not errors
        report.update(browser_errors=errors, controlled_changes=[
            'Private provisional artist reconciled through the normal controller',
            'Private broad output cleanup', 'App clock advanced beyond saved report expiry'],
            publication_sha256=hashlib.sha256(json.dumps(saved, sort_keys=True).encode()).hexdigest())
        report_file('patterns-retention-rendered.json').write_text(json.dumps(report, indent=2) + '\n')
