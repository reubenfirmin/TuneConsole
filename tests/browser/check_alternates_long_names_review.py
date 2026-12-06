"""Independent layout check using the title from the owner's report."""
import json

import pytest
from playwright.sync_api import expect

from tests.browser.quiet_action_support import action_evidence, quiet_actions_app
from tests.browser.test_quiet_playlist_actions_browser import prepare_playlist
from tests.conftest import _track

pytestmark = pytest.mark.browser


@pytest.mark.parametrize('viewport', [(1024, 768), (1920, 1080)])
def test_reported_song_long_alternates_remain_usable(
        quiet_actions_app, page, action_evidence, viewport):
    case = quiet_actions_app
    prepare_playlist(case, 'add-tracks')
    title = 'Le voyage de Pénélope'
    anchor = _track('air-review-anchor', title, 'Air', dur=191, set_video_id='set-air-review-anchor')
    anchor_id = case['store'].tracks.upsert_track('air-review-anchor', title, 'Air', 'Moon Safari', 191)
    next_id = case['store'].playlists.get_playlist_track_ids(case['source'])[1]
    case['store'].playlists.set_playlist_tracks(case['source'], [anchor_id, next_id])
    case['main']._catalog[anchor['videoId']] = anchor
    case['main']._tracks['SOURCE'][0] = anchor
    case['store'].playlists.repository.seed_import_baseline(case['source'], 'Source mix', [
        {'video_id': track['videoId'], 'handle': track['setVideoId']}
        for track in case['main']._tracks['SOURCE']])
    versions = [_track(
        f'air-review-{index}',
        title + (' (Live at the Royal Albert Hall, London, complete performance)' if index % 2
                 else ' (Official Audio from Moon Safari, 25th Anniversary Edition)'),
        'Air with Nicolas Godin and Jean-Benoît Dunckel', dur=191 + index * 17)
        for index in range(14)]
    case['main']._search_results = versions
    case['main']._catalog.update({track['videoId']: track for track in versions})
    page.set_viewport_size({'width': viewport[0], 'height': viewport[1]})
    page.goto(f"{case['base']}/playlist/{case['source']}")
    page.get_by_role('button', name=f'More actions for {title}', exact=True).click()
    entry = page.get_by_role('menuitem', name='Find alternate versions', exact=True)
    expect(entry).to_be_visible()
    page.screenshot(path=f'/tmp/tuneconsole-root-review-2068-menu-{viewport[0]}.png')
    entry.click()
    dialog = page.get_by_role('dialog', name='Alternate versions', exact=True)
    expect(dialog.locator('..')).to_have_css('opacity', '1')
    rows = dialog.locator('.alt-row')
    expect(rows).to_have_count(14)
    first, last = rows.first, rows.last
    expect(first.locator('.alt-dur')).to_have_text('3:11')
    first.locator('input').check()
    page.screenshot(path=f'/tmp/tuneconsole-root-review-2068-long-top-{viewport[0]}.png')
    last.scroll_into_view_if_needed()
    last.locator('input').check()
    last.locator('.entity-thumbnail').hover()
    play = last.get_by_role('link', name='Play ' + versions[-1]['title'], exact=True)
    expect(play).to_have_css('opacity', '1')
    expect(last.locator('.alt-dur')).to_have_text('6:52')
    expect(dialog.get_by_role('button', name='Add to playlist', exact=True)).to_be_in_viewport()
    page.screenshot(path=f'/tmp/tuneconsole-root-review-2068-long-selected-{viewport[0]}.png')
    selected = [json.loads(first.locator('input').input_value()),
                json.loads(last.locator('input').input_value())]
    assert [row['duration'] for row in selected] == [191, 412]
    dialog.get_by_role('button', name='Add to playlist', exact=True).click()
    expect(dialog).not_to_be_visible()
    saved = case['store'].charts.playlist_tracks_detail(case['source'])
    assert [track['video_id'] for track in saved] == [
        'air-review-anchor', 'air-review-0', 'air-review-13', 'next-song']
    assert [track['duration'] for track in saved[1:3]] == [191, 412]
