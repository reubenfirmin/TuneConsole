"""Observe the saved Liked Music count through its ordinary remove action."""
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser.quiet_action_support import action_evidence, quiet_actions_app  # noqa: F401
from tests.test_rating_capture import eventually
from yt_playlist.library import ratings

pytestmark = pytest.mark.browser


def settled_capture(page, path):
    page.wait_for_function('''() => !document.getAnimations().some(animation =>
        animation.playState === 'running' && animation.effect.getTiming().iterations !== Infinity)''')
    page.screenshot(path=path)


def test_final_unlike_matches_playlist_summary_and_empty_detail(
        quiet_actions_app, page, action_evidence, pytestconfig):
    case = quiet_actions_app
    store, pid = case['store'], case['system']
    ratings.record_confirmed(store, case['main_id'], 'owned-song', 'LIKE', 50.)
    assert store.playlists.get_playlist(pid).track_count == 1
    output = Path(pytestconfig.getoption('--output'))
    output.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(case['base'] + '/playlists')
    row = page.locator(f'tr[data-playlist-id="{pid}"]:visible')
    expect(row.locator('td.num.mono')).to_have_text('1')
    settled_capture(page, output / 'liked-count-before.png')
    row.get_by_role('link', name='Liked Music', exact=True).click()
    expect(page.locator('#playlist-track-count')).to_have_text('1')
    page.get_by_role('button', name='More actions for Owned Song', exact=True).click()
    expect(page.get_by_role('menuitem', name='Remove from playlist', exact=True)).to_be_visible()
    settled_capture(page, output / 'liked-remove-menu.png')
    page.get_by_role('menuitem', name='Remove from playlist', exact=True).click()
    expect(page.get_by_role('heading', name='Remove track?', exact=True)).to_be_visible()
    page.get_by_role('button', name='Remove', exact=True).click()
    expect(page.locator('tr.srow[data-vid="owned-song"]')).to_have_count(0)
    eventually(lambda: store.playlists.get_playlist(pid).track_count == 0)
    assert store.playlists.get_playlist_track_ids(pid) == []
    assert case['main'].rated == [('owned-song', 'INDIFFERENT')]
    page.reload()
    expect(page.locator('#playlist-track-count')).to_have_text('0')
    expect(page.get_by_text('This playlist has no tracks.', exact=True)).to_be_visible()
    settled_capture(page, output / 'liked-empty-detail.png')
    page.get_by_role('link', name='Playlists', exact=True).click()
    row = page.locator(f'tr[data-playlist-id="{pid}"]:visible')
    expect(row.locator('td.num.mono')).to_have_text('0')
    settled_capture(page, output / 'liked-count-after.png')
    (output / 'liked-count.json').write_text(json.dumps({
        'playlist_id': pid, 'account_id': case['main_id'],
        'provider_ratings': case['main'].rated,
        'saved_count': store.playlists.get_playlist(pid).track_count,
        'saved_tracks': store.playlists.get_playlist_track_ids(pid),
        'rendered_summary': row.inner_text(),
    }, indent=2))
