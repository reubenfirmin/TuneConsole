"""Add ordinary discovery and complete captures to the original restored journey."""
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser import test_cluster_restore_sources_browser as original
from tests.test_clusters_route import seed_cluster_discoveries


DATA = original.DATA


@pytest.mark.browser
@pytest.mark.parametrize('use_alternate', [False, True], ids=['omit', 'alternate'])
def test_restored_cluster_play_is_discoverable(live_app, store, page, use_alternate, request,
                                              monkeypatch):
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    seed = seed_cluster_discoveries(store)
    # Prepare the original fixture once, before ordinary navigation. The
    # original journey's setup otherwise republishes the same fixture twice.
    monkeypatch.setattr(original, 'seed_cluster_discoveries', lambda _: seed)
    page.set_viewport_size({'width': 1600, 'height': 1050})
    page.goto(live_app + '/playlists')
    link = page.get_by_role('link', name='Clusters', exact=True)
    expect(link).to_be_visible()
    page.screenshot(path=output / f'clusters-discovery-{use_alternate}.png', full_page=True)
    link.click()
    expect(page.get_by_role('textbox', name='Add artists, playlists, or songs to the central cluster')).to_be_visible()
    original.test_restored_canvas_refreshes_playback_without_changing_graph(
        live_app, store, page, use_alternate)
    page.screenshot(path=output / f'clusters-restored-{use_alternate}.png', full_page=True)
    if use_alternate:
        capture = Path('/tmp/tuneconsole-1906-cluster-thumbnail.png')
        (output / 'clusters-original-visible-play.png').write_bytes(capture.read_bytes())
    (output / f'clusters-restored-{use_alternate}.json').write_text(json.dumps({
        'url': page.url,
        'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
        'nodes': page.evaluate(f'{DATA}.nodes'),
        'journey': page.evaluate(f'{DATA}.journey'),
        'selected': page.evaluate('window.clusterPlayed || []'),
        'source_boundary': 'Current private app; controller input captured by the original journey; no installed audio',
    }, indent=2) + '\n')
