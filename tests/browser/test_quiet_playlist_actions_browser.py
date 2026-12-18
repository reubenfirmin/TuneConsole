"""Actual playlist actions preserve their controls through quiet GET recovery."""
import json
import inspect
import threading
from unittest.mock import Mock

import pytest
from playwright.sync_api import expect

from tests.browser.quiet_action_support import action_evidence, assert_quiet_action, quiet_actions_app
from tests.conftest import _track
from tests.test_quiet_playlist_actions import diagnostic
from yt_playlist.core.config import AccountConfig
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
    store.youtube.repository.seed_import_baseline(pid, 'Source mix', [
        {'video_id': track['videoId'], 'handle': track['setVideoId']}
        for track in provider.get_playlist('SOURCE')['tracks']])
    target = store.playlists.upsert_playlist(case['main_id'], 'COPY-DEST', 'Copy destination', 0, '', 100)
    provider._tracks['COPY-DEST'] = []
    case['copy_target'] = target


def open_action(case, page, operation, *, via_playlists=False):
    page.set_viewport_size({'width': 1440, 'height': 1000})
    url = case['base'] + ('/playlists' if operation == 'copy-into' else f"/playlist/{case['source']}")
    if via_playlists:
        page.goto(case['base'] + '/playlists')
        page.evaluate('window.playlistIndexDocument = document')
        page.locator(f'tr[data-playlist-id="{case["source"]}"]:visible a.ptitle').click()
        expect(page).to_have_url(url)
        expect(page.get_by_role('button', name='More actions for Owned Song', exact=True)).to_be_visible()
        assert page.evaluate('window.playlistIndexDocument === document')
    else:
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
        dialog.locator('input[name="track"]').first.check()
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


@pytest.mark.parametrize('viewport', [(1440, 1000)])
def test_alternate_versions_scrolling_list_adds_selected_versions(
        quiet_actions_app, page, action_evidence, viewport, monkeypatch):
    case = quiet_actions_app
    # These choice events need one identifiable main account. The general
    # action fixture deliberately seeds three accounts without brand IDs.
    case['store'].accounts.replace_accounts([
        AccountConfig('Main', None, True, account_id=case['main_id'])])
    prepare_playlist(case, 'add-tracks')
    versions = [_track(f'version-{index}', f'Owned Song (Live {index + 1:02})',
                       'Artist & Friends', dur=200 + index)
                for index in range(14)]
    case['main']._search_results = versions
    case['main']._catalog.update({track['videoId']: track for track in versions})
    for track in versions:
        track.pop('duration_seconds')
    case['main']._song_durations.update({f'version-{index}': 200 + index for index in range(14)})
    release = threading.Event()
    active, peak, calls = 0, 0, []
    lock = threading.Lock()
    original = case['main'].get_song
    def delayed_duration(video):
        nonlocal active, peak
        with lock:
            calls.append(video)
            active += 1
            peak = max(peak, active)
        try:
            release.wait()
            return original(video)
        finally:
            with lock:
                active -= 1
    monkeypatch.setattr(case['main'], 'get_song', delayed_duration)
    try:
        _alternate_scrolling_workflow(case, page, action_evidence, viewport, release)
        assert set(calls) == {f'version-{index}' for index in range(14)}
        assert peak <= 3
    finally:
        release.set()


def _alternate_scrolling_workflow(case, page, action_evidence, viewport, release):
    page.set_viewport_size({'width': viewport[0], 'height': viewport[1]})
    page.goto(f"{case['base']}/playlist/{case['source']}")
    page.get_by_role('button', name='More actions for Owned Song', exact=True).click()
    entry = page.get_by_role('menuitem', name='Find alternate versions', exact=True)
    expect(entry).to_be_visible()
    entry.click()
    dialog = page.get_by_role('dialog', name='Alternate versions', exact=True)
    results = dialog.locator('.alt-list')
    expect(results.locator('.alt-row')).to_have_count(14)
    expect(results.locator('.alt-dur').first).to_have_text('-')
    expect(dialog.get_by_role('button', name='Add to playlist', exact=True)).to_be_enabled()
    expect(results.get_by_role('link', name='Play', exact=True)).to_have_count(0)
    expect(dialog.get_by_role('button', name='Search again', exact=True)).to_have_count(0)
    expect(dialog.locator('.modal-head .song-dialog-close')).to_be_visible()
    expect(dialog.locator('.modal-actions').get_by_role('button', name='Cancel', exact=True)).to_have_count(0)
    # Verify custom dark scrollbar styling is applied and flush to the modal's right-hand edge.
    assert results.evaluate('el => el.offsetWidth - el.clientWidth <= 10')
    assert results.evaluate('el => el.scrollHeight > el.clientHeight')
    dlg_box, res_box = dialog.bounding_box(), results.bounding_box()
    assert abs((res_box['x'] + res_box['width']) - (dlg_box['x'] + dlg_box['width'])) <= 2
    expect(dialog.locator('..')).to_have_css('opacity', '1')
    page.evaluate('document.fonts.ready')
    page.screenshot(path=action_evidence + '-scrolling-top.png')

    results.locator('input[data-video-id="version-0"]').check()
    results.hover()
    page.mouse.wheel(0, 1800)
    page.wait_for_function("document.querySelector('.alt-list').scrollTop > 0")
    last = results.locator('.alt-row').last
    last.locator('input').check()
    play = last.get_by_role('link', name='Play Owned Song (Live 14)', exact=True)
    last.locator('.entity-thumbnail').hover()
    expect(play).to_have_css('opacity', '1')
    expect(play).to_have_attribute(
        'href', 'https://music.youtube.com/watch?v=version-13')
    play.focus()
    expect(play).to_have_css('opacity', '1')
    page.route('**/play', lambda route: route.fulfill(json={'ok': True}))
    with page.expect_request('**/play') as played:
        play.click()
    assert played.value.post_data_json == {'url': 'https://music.youtube.com/watch?v=version-13'}
    before = results.evaluate('el => {window.alternateList2068 = el; return el.scrollTop;}')
    release.set()
    expect(last.locator('.alt-dur')).to_have_text('3:33')
    expect(results.locator('.alt-dur').first).to_have_text('3:20')
    assert results.evaluate('el => el === window.alternateList2068 && el.scrollTop === ' + str(before))
    expect(results.locator('input[data-video-id="version-0"]')).to_be_checked()
    expect(last.locator('input')).to_be_checked()
    assert json.loads(last.locator('input').input_value())['duration'] == 213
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
    events = case['store'].player_events.player_events_since(0, kind='alt_version')
    assert [(event['video_id'], json.loads(event['payload'])) for event in events] == [
        ('version-0', {'old': 'owned-song', 'new': 'version-0'}),
        ('version-13', {'old': 'owned-song', 'new': 'version-13'}),
    ]
    assert all(event['account_id'] == case['main_id'] and event['playlist_ytm_id'] == 'SOURCE'
               for event in events)
    page.reload()
    assert page.locator('tr.srow').evaluate_all('(rows) => rows.map(row => row.dataset.vid)') == expected
    assert_quiet_action(page)


@pytest.mark.parametrize('switch_song', [False, True], ids=['leave-closed', 'switch-song'])
def test_alternate_duration_cancels_on_close(quiet_actions_app, page, monkeypatch, switch_song):
    case = quiet_actions_app
    prepare_playlist(case, 'add-tracks')
    case['main']._search_results = [_track('old-version', 'Owned Song (Live)', 'Artist', dur=None)]
    release, started, finished = threading.Event(), threading.Event(), threading.Event()
    original = case['main'].get_song
    case['main']._song_durations['new-version'] = 300
    def get_song(video):
        if video != 'old-version':
            return original(video)
        started.set()
        try:
            release.wait()
            return {'videoDetails': {'videoId': video, 'lengthSeconds': '257'}}
        finally:
            finished.set()
    monkeypatch.setattr(case['main'], 'get_song', get_song)
    try:
        open_action(case, page, 'add-tracks')
        dialog = page.get_by_role('dialog', name='Alternate versions', exact=True)
        assert started.wait(5)
        # Opening another song also cancels the lookup. Closing alone must
        # abort it while the provider is blocked, before the 20-second timeout.
        with page.expect_event('requestfailed', timeout=5000,
                               predicate=lambda request: '/alternates/duration?video_id=old-version' in request.url) as failed:
            dialog.get_by_role('button', name='Close', exact=True).click()
            if switch_song:
                case['main']._search_results = [_track('new-version', 'Next Song (Live)', 'Artist', dur=None)]
                page.get_by_role('button', name='More actions for Next Song', exact=True).click()
                page.get_by_role('menuitem', name='Find alternate versions', exact=True).click()
        assert failed.value.failure == 'net::ERR_ABORTED'
        if not switch_song:
            expect(dialog).not_to_be_visible()
            assert_quiet_action(page)
            return
        expect(dialog.locator('h3')).to_contain_text('Next Song')
        expect(dialog.locator('.alt-dur')).to_have_text('5:00')
        release.set()
        assert finished.wait(5)
        expect(dialog.locator('.alt-dur')).to_have_text('5:00')
        expect(dialog.locator('input[data-video-id="new-version"]')).not_to_be_checked()
        expect(dialog.locator('input[data-video-id="old-version"]')).to_have_count(0)
        assert_quiet_action(page)
    finally:
        release.set()


def prepare_alternate_pair(case):
    prepare_playlist(case, 'add-tracks')
    case['main']._search_results = [
        _track('owned-live', 'Owned Song (Live)', 'Artist', dur=None),
        _track('other-version', 'Owned Song (Remix)', 'Artist', dur=None)]
    case['main']._song_durations.update({'owned-live': 300, 'other-version': 257})


@pytest.mark.parametrize('via_playlists', [False, True], ids=['direct', 'from-playlists'])
def test_add_alternate_versions_once(quiet_actions_app, page, via_playlists):
    case = quiet_actions_app
    prepare_alternate_pair(case)
    url, submit = open_action(case, page, 'add-tracks', via_playlists=via_playlists)
    dialog = page.get_by_role('dialog', name='Alternate versions', exact=True)
    expect(dialog.locator('.alt-dur')).to_have_text(['5:00', '4:17'])
    dialog.locator('input[data-video-id="other-version"]').check()
    posts = []
    page.on('request', lambda req: posts.append(req.method) if req.url == url + '/add-tracks' else None)
    submit()
    expect(dialog).not_to_be_visible()
    rows = page.locator('#playlist-track-body tr.srow')
    expect(rows).to_have_count(4)
    expected = ['owned-song', 'owned-live', 'other-version', 'next-song']
    assert rows.evaluate_all('rows => rows.map(row => row.dataset.vid)') == expected
    saved = case['store'].charts.playlist_tracks_detail(case['source'])
    assert [track['video_id'] for track in saved] == expected
    assert posts == ['POST']


@pytest.mark.parametrize('failure', ['unavailable', 'mismatched', 'malformed'])
def test_alternate_duration_failure_keeps_other_times_selection_and_add(
        quiet_actions_app, page, failure):
    case = quiet_actions_app
    prepare_alternate_pair(case)

    def fail_time(route):
        if failure == 'unavailable':
            route.fulfill(status=503, body='')
        elif failure == 'mismatched':
            route.fulfill(json={'video_id': 'different-video', 'duration': 999})
        else:
            route.fulfill(content_type='application/json', body='internal-diagnostic-879: invalid metadata')
    page.route('**/alternates/duration?video_id=owned-live', fail_time)
    open_action(case, page, 'add-tracks')
    dialog = page.get_by_role('dialog', name='Alternate versions', exact=True)
    first, second = dialog.locator('.alt-row').all()
    expect(first.locator('.alt-dur')).to_have_text('-')
    expect(second.locator('.alt-dur')).to_have_text('4:17')
    expect(first.locator('input')).to_be_checked()
    second.locator('input').check()
    dialog.get_by_role('button', name='Add to playlist', exact=True).click()
    expect(dialog).not_to_be_visible()
    expected = ['owned-song', 'owned-live', 'other-version', 'next-song']
    saved = case['store'].charts.playlist_tracks_detail(case['source'])
    assert [track['video_id'] for track in saved] == expected
    assert [track['duration'] for track in saved[1:3]] == [300, 257]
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
    assert target in store.youtube.mirror_batch()
    assert store.youtube.playback_plan(target) == {'kind': 'local'}

    # This fixture disables background work. Start only the real mirror worker
    # after observing the local commit and GET recovery, then drain it before
    # releasing the fixture's Store.
    ctx = case['app'].state.ctx
    ctx.work.run_worker('playlist_mirror', BackgroundJobs(ctx)._mirror)
    assert store.youtube.playback_plan(target) == {'kind': 'local'}
    # Sending the update and observing it are separate ordinary mirror turns.
    ctx.work.run_worker('playlist_mirror', BackgroundJobs(ctx)._mirror)
    assert store.youtube.playback_plan(target) == {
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
