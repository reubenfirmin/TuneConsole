"""Actual playlist actions preserve their controls through quiet GET recovery."""
import json
import inspect
from unittest.mock import Mock

import pytest
from playwright.sync_api import expect

from tests.browser.quiet_action_support import action_evidence, assert_quiet_action, quiet_actions_app
from tests.conftest import _track
from tests.test_quiet_playlist_actions import diagnostic
from yt_playlist.util.action_kinds import ADD_TRACKS
from yt_playlist.web.background_jobs import BackgroundJobs

pytestmark = pytest.mark.browser


@pytest.fixture(scope='session')
def browser_type_launch_args(browser_type_launch_args):
    # Paint native scrollbars so the dialog's requested styling is inspectable.
    return {**browser_type_launch_args, 'ignore_default_args': [
        *browser_type_launch_args.get('ignore_default_args', []), '--hide-scrollbars']}


def prepare_playlist(case, operation):
    store, provider, pid = case['store'], case['main'], case['source']
    tracks = [_track(vid, title, 'Artist & Friends', set_video_id='set-' + vid)
        for vid, title in [('owned-song', 'Owned Song'), ('next-song', 'Next Song'),
                           ('owned-live', 'Owned Song (Live)')]]
    provider._catalog.update({track['videoId']: track for track in tracks})
    provider._tracks['SOURCE'] = list(tracks[:2])
    provider._search_results = [tracks[2]]
    ids = [store.tracks.upsert_track(track['videoId'], track['title'], 'Artist & Friends', 'Album', 200)
           for track in tracks[:2]]
    if operation == 'retry-placement':
        provider._tracks['SOURCE'].append(tracks[2])
        ids.append(store.tracks.upsert_track('owned-live', 'Owned Song (Live)', 'Artist & Friends', 'Album', 200))
        case['placement_id'] = store.actions.record_action(ADD_TRACKS, '{}', json.dumps({
            'playlist_id': pid, 'after_video_id': 'owned-song', 'video_ids': ['owned-live']}),
            'pending', '{}', 100)
    store.playlists.set_playlist_tracks(pid, ids)
    store.playlists.set_playlist_track_count(pid, len(ids), 100)
    provider._playlist_metadata['SOURCE'] = {'playlistId': 'SOURCE', 'title': 'Source mix'}
    store.playlists.repository.seed_import_baseline(pid, 'Source mix', [
        {'video_id': track['videoId'], 'handle': track['setVideoId']}
        for track in provider.get_playlist('SOURCE')['tracks']])
    target = store.playlists.upsert_playlist(case['main_id'], 'COPY-DEST', 'Copy destination', 0, '', 100)
    provider._tracks['COPY-DEST'] = []
    case['copy_target'] = target


def open_action(case, page, operation):
    page.set_viewport_size({'width': 1440, 'height': 1000})
    url = case['base'] + ('/playlists' if operation == 'copy-into' else f"/playlist/{case['source']}")
    page.goto(url)
    page.evaluate('window.quiet879Document = document')
    if operation == 'copy-into':
        page.locator(f'tr[data-playlist-id="{case["source"]}"]:visible input[type=checkbox]').check()
        page.get_by_role('button', name='Copy into', exact=True).click()
        page.locator('select[x-model="copyIntoTarget"]').select_option(str(case['copy_target']))
        return url, lambda: page.get_by_role('button', name='Copy in', exact=True).click()
    if operation == 'rename':
        page.get_by_role('heading', name='Source mix', exact=True).click()
        page.locator('input.title-input').fill('Keep this rename draft')
        return url, lambda: page.locator('input.title-input').press('Enter')
    if operation == 'retry-placement':
        return url, lambda: page.get_by_role('button', name='Retry placement', exact=True).click()
    page.get_by_role('button', name='More actions for Owned Song', exact=True).click()
    if operation == 'add-tracks':
        page.get_by_role('menuitem', name='Find alternate versions', exact=True).click()
        dialog = page.get_by_role('dialog', name='Alternate versions', exact=True)
        expect(dialog.get_by_text('Owned Song (Live)', exact=True)).to_be_visible()
        dialog.locator('input[name="track"]').check()
        return url, lambda: dialog.get_by_role('button', name='Add to playlist', exact=True).click()
    page.get_by_role('menuitem', name='Remove from playlist', exact=True).click()
    return url, lambda: page.get_by_role('button', name='Remove', exact=True).click()


def assert_retained(case, page, operation):
    if operation == 'copy-into':
        expect(page.locator(f'tr[data-playlist-id="{case["source"]}"]:visible input[type=checkbox]')).to_be_checked()
        expect(page.locator('select[x-model="copyIntoTarget"]')).to_have_value(str(case['copy_target']))
        expect(page.get_by_role('button', name='Copy in', exact=True)).to_be_enabled()
        expect(page.get_by_text('Copy was not confirmed. Review the destination before copying again.', exact=True)).to_be_visible()
    elif operation == 'rename':
        expect(page.locator('input.title-input')).to_be_visible()
        expect(page.locator('input.title-input')).to_have_value('Keep this rename draft')
        expect(page.get_by_text('Rename was not confirmed. Review the playlist name before trying again.', exact=True)).to_be_visible()
    elif operation == 'retry-placement':
        expect(page.get_by_role('button', name='Retry placement', exact=True)).to_be_enabled()
        expect(page.get_by_text('Placement is still pending. Review the playlist before trying again.', exact=True)).to_be_visible()
    elif operation == 'add-tracks':
        dialog = page.get_by_role('dialog', name='Alternate versions', exact=True)
        expect(dialog).to_be_visible()
        expect(dialog.locator('input[name="track"]')).to_be_checked()
        expect(dialog.get_by_role('button', name='Add to playlist', exact=True)).to_be_enabled()
        expect(dialog.get_by_text('Addition was not confirmed. Review the playlist before adding again.', exact=True)).to_be_visible()
    else:
        expect(page.get_by_role('heading', name='Remove track?', exact=True)).to_be_visible()
        expect(page.get_by_role('button', name='Remove', exact=True)).to_be_enabled()
        expect(page.get_by_text('Removal was not confirmed. Review the playlist before removing again.', exact=True)).to_be_visible()
        expect(page.locator('tr.srow[data-vid="owned-song"]')).to_be_visible()


@pytest.mark.parametrize('viewport', [(1024, 768), (1440, 1000), (1920, 1080)])
def test_alternate_versions_scrolling_list_adds_selected_versions(
        quiet_actions_app, page, action_evidence, viewport):
    case = quiet_actions_app
    prepare_playlist(case, 'add-tracks')
    versions = [_track(f'version-{index}', f'Owned Song (Live {index + 1:02})',
                       'Artist & Friends', dur=200 + index)
                for index in range(14)]
    case['main']._search_results = versions
    case['main']._catalog.update({track['videoId']: track for track in versions})
    page.set_viewport_size({'width': viewport[0], 'height': viewport[1]})
    page.goto(f"{case['base']}/playlist/{case['source']}")
    page.get_by_role('button', name='More actions for Owned Song', exact=True).click()
    entry = page.get_by_role('menuitem', name='Find alternate versions', exact=True)
    expect(entry).to_be_visible()
    entry.click()
    dialog = page.get_by_role('dialog', name='Alternate versions', exact=True)
    results = dialog.locator('.alt-list')
    expect(results.locator('.alt-row')).to_have_count(14)
    expect(dialog.get_by_role('button', name='Search again', exact=True)).to_have_count(0)
    expect(results).to_have_css('scrollbar-width', 'thin')
    assert results.evaluate('el => getComputedStyle(el).scrollbarColor') != 'auto'
    assert results.evaluate('el => el.scrollHeight > el.clientHeight')
    expect(dialog.locator('..')).to_have_css('opacity', '1')
    page.evaluate('document.fonts.ready')
    page.screenshot(path=action_evidence + '-scrolling-top.png')

    results.locator('input[data-video-id="version-0"]').check()
    results.hover()
    page.mouse.wheel(0, 1800)
    page.wait_for_function("document.querySelector('.alt-list').scrollTop > 0")
    last = results.locator('.alt-row').last
    last.locator('input').check()
    expect(last.get_by_role('link', name='Play', exact=True)).to_have_attribute(
        'href', 'https://music.youtube.com/watch?v=version-13')
    last_box, list_box = last.bounding_box(), results.bounding_box()
    assert last_box['y'] >= list_box['y']
    assert last_box['y'] + last_box['height'] <= list_box['y'] + list_box['height'] + 1
    expect(dialog.get_by_role('button', name='Add to playlist', exact=True)).to_be_in_viewport()
    page.screenshot(path=action_evidence + '-scrolling-selected.png')
    dialog.get_by_role('button', name='Add to playlist', exact=True).click()
    expect(dialog).not_to_be_visible()
    expect(page.locator('tr.srow[data-vid="version-13"]')).to_be_visible()
    expected = ['owned-song', 'version-0', 'version-13', 'next-song']
    saved = case['store'].charts.playlist_tracks_detail(case['source'])
    assert [track['video_id'] for track in saved] == expected
    assert [track['duration'] for track in saved[1:3]] == [200, 213]
    page.reload()
    assert page.locator('tr.srow').evaluate_all('(rows) => rows.map(row => row.dataset.vid)') == expected
    assert_quiet_action(page)






@pytest.mark.parametrize('operation', ['add-tracks'])
def test_completed_real_mutation_with_lost_receipt_is_only_reconciled_with_get(
        quiet_actions_app, page, operation, action_evidence, monkeypatch):
    case = quiet_actions_app
    prepare_playlist(case, operation)
    store, provider = case['store'], case['main']
    wake = Mock(wraps=store.playlists.wake)
    monkeypatch.setattr(store.playlists, 'wake', wake)
    url, submit = open_action(case, page, operation)
    path = '/playlists/copy-into' if operation == 'copy-into' else f"/playlist/{case['source']}/{operation}"
    posts, completed = [], []
    page.on('request', lambda request: posts.append(request.method) if request.url.endswith(path) else None)

    def lose_receipt(route):
        actual = route.fetch()
        completed.append(actual.status)
        assert actual.status == 200
        route.fulfill(status=503, headers={'HX-Reswap': 'none'}, body='')

    page.route('**' + path, lose_receipt)
    with page.expect_response(lambda response: response.url == url and response.request.method == 'GET') as refreshed:
        with page.expect_response('**' + path) as failed:
            submit()
        assert failed.value.status == 503
    assert refreshed.value.status == 200 and completed == [200] and posts == ['POST']
    assert page.evaluate('window.quiet879Document === document')
    assert_retained(case, page, operation)
    target = case['source']
    saved = store.charts.playlist_tracks_detail(target)
    videos = [track['video_id'] for track in saved]
    assert videos == ['owned-song', 'owned-live', 'next-song']
    assert provider.added == []
    wake.assert_called()
    assert target in store.playlists.repository.mirror_batch()
    assert store.playlists.playback_plan(target) == {'kind': 'local'}

    # This fixture disables background work. Start only the real mirror worker
    # after observing the local commit and GET recovery, then drain it before
    # releasing the fixture's Store.
    ctx = case['app'].state.ctx
    ctx.work.run_worker('playlist_mirror', BackgroundJobs(ctx)._mirror)
    assert store.playlists.playback_plan(target) == {
        'kind': 'provider', 'provider_id': 'SOURCE', 'first_video_id': 'owned-song'}
    assert provider.added == [('SOURCE', ['owned-live'])]
    assert [track['videoId'] for track in provider.get_playlist('SOURCE')['tracks']] == videos
    assert store.charts.playlist_tracks_detail(target) == saved
    assert_quiet_action(page)
    page.evaluate('document.fonts.ready')
    expect(page.locator('main')).to_have_css('opacity', '1')
    page.screenshot(path=action_evidence + '-real-mutation-lost-receipt.png')
    page.reload()
    assert completed == [200] and posts == ['POST']
    assert provider.added == [('SOURCE', ['owned-live'])]
    assert not provider.removed
    assert len(provider.edited) == 1
    expect(page.locator('tr.srow[data-vid="owned-live"]')).to_be_visible()
    assert store.charts.playlist_tracks_detail(target) == saved
    assert_quiet_action(page)
    page.evaluate('document.fonts.ready')
    expect(page.locator('main')).to_have_css('opacity', '1')
    page.screenshot(path=action_evidence + '-real-mutation-reloaded.png', full_page=True)
