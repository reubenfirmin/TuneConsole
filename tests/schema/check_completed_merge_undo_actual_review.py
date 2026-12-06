"""Review the completed Part Three action's real journal using isolated provider writes."""
from contextlib import closing
import json
import socket
import sys
from time import time

from fastapi.testclient import TestClient
import pytest
import uvicorn
from playwright.sync_api import expect

from tests.conftest import _track
from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from tests.test_undo_recovery import RecoveryClient
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


def test_completed_part_three_undo_restores_original_keeper_without_intervening_edits(monkeypatch, tmp_path):
    path = managed_database()
    if path is None:
        pytest.skip('Requires managed actual-library snapshot after Part Three Apply')
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path))
    monkeypatch.setattr(updatecheck, 'install_kind', lambda: 'dev')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev2052-review')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        action = store.actions.get_action(1707209)
        undo = json.loads(action.undo_json)
        assert action.status == 'executed' and not json.loads(action.params_json).get('partial')
        keeper = store.playlists.get_playlist(497)
        entry, = undo['restored']
        assert entry['phase'] == 'complete' and len(entry['prev']) == 31
        state = store.playlists.mirror_state(keeper.id)
        baseline = json.loads(state['mirror_baseline'])
        current = baseline['items']
        assert len(current) == 34
        _, backup = store.actions.backups.reference(entry['backup'])
        original = backup['tracks']
        assert len(original) == 31
        by_handle = {item['handle']: item['video_id'] for item in current if item.get('handle')}
        expected = [by_handle.get(track.get('set_video_id'), track['video_id']) for track in original]
        client = RecoveryClient({keeper.provider_playlist_id: [item['video_id'] for item in current]})
        client._tracks[keeper.provider_playlist_id] = [
            _track(item['video_id'], item['video_id'], 'Artist', set_video_id=item.get('handle'))
            for item in current]
        client.metadata[keeper.provider_playlist_id] = {'title': keeper.title, 'description': backup.get('description')}
        report = {'action': action.id, 'expected_keeper': expected,
                  'before_keeper': [item['video_id'] for item in current],
                  'retained_post': entry['post_state'],
                  'scope': 'Managed actual completed journal and memberships; controlled provider and no intervening edits'}
        app = create_app(store, lambda: {keeper.account_id: client}, now_fn=time, background_work=False)
        try:
            with TestClient(app, base_url='http://localhost') as http:
                response = http.post(f'/undo/{action.id}', follow_redirects=False)
                report.update(http_status=response.status_code, location=response.headers.get('location'))
            actual = [track['videoId'] for track in client._tracks[keeper.provider_playlist_id]]
            report.update(after_keeper=actual, created=client.created,
                          action_status=store.actions.get_action(action.id).status,
                          saved_keeper=[row[1] for row in store.playlists.get_playlist_tracks_with_meta(keeper.id)],
                          undo_after=json.loads(store.actions.get_action(action.id).undo_json))
            assert report['action_status'] == 'undone'
            assert len(actual) == 31
            assert actual == expected
            assert report['saved_keeper'] == expected
            assert len(client.created) == 1
        finally:
            report_file('completed-merge-undo-review.json').write_text(json.dumps(report, indent=2) + '\n')


@pytest.mark.browser
def test_completed_merge_undo_discovered_in_action_log(page, monkeypatch, tmp_path):
    evidence = {'scope': 'Private actual-library snapshot; controlled provider; no audio',
                'python': sys.version, 'errors': []}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires managed actual-library snapshot after Part Three Apply')
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path))
    monkeypatch.setattr(updatecheck, 'install_kind', lambda: 'dev')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev2175-review')
    page.set_viewport_size({'width': 1600, 'height': 1000})
    page.set_default_timeout(30000)
    page.on('pageerror', lambda error: evidence['errors'].append(str(error)))
    with closing((store := Store(path)).conn):
        store.init_schema()
        action = store.actions.get_action(1707209)
        assert action.status == 'executed'
        entry, = json.loads(action.undo_json)['restored']
        keeper = store.playlists.get_playlist(497)
        current = json.loads(store.playlists.mirror_state(keeper.id)['mirror_baseline'])['items']
        _, backup = store.actions.backups.reference(entry['backup'])
        by_handle = {item['handle']: item['video_id'] for item in current if item.get('handle')}
        expected = [by_handle.get(track.get('set_video_id'), track['video_id'])
                    for track in backup['tracks']]
        assert len(current) == 34 and len(expected) == 31
        details = {row['video_id']: row for row in store.charts.playlist_tracks_detail(keeper.id)}
        client = RecoveryClient({keeper.provider_playlist_id: [item['video_id'] for item in current]})
        client._tracks[keeper.provider_playlist_id] = [
            _track(item['video_id'], details[item['video_id']]['title'],
                   details[item['video_id']]['artist'], set_video_id=item.get('handle'))
            for item in current]
        client._catalog.update({track['videoId']: track for track in client._tracks[keeper.provider_playlist_id]})
        client.metadata[keeper.provider_playlist_id] = {'title': keeper.title,
                                                       'description': backup.get('description')}
        app = create_app(store, lambda: {keeper.account_id: client}, background_work=False)
        try:
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                base = f'http://127.0.0.1:{listener.getsockname()[1]}'
                server = uvicorn.Server(uvicorn.Config(app, log_level='warning'))
                with LiveServer(server, sockets=[listener]):
                    page.goto(base + '/playlists')
                    page.get_by_role('button', name='Tools', exact=True).click()
                    expect(page.get_by_role('link', name='Audit', exact=True)).to_be_visible()
                    page.screenshot(path=report_file('2175-tools.png'), full_page=True)
                    page.screenshot(path=report_file('2175-tools-viewport.png'))
                    page.get_by_role('link', name='Audit', exact=True).click()
                    page.get_by_role('link', name='Action Log', exact=True).click()
                    undo = page.locator(f'form[action="/undo/{action.id}"] button')
                    expect(undo).to_have_text('Undo')
                    undo.scroll_into_view_if_needed()
                    page.screenshot(path=report_file('2175-action-log-before.png'), full_page=True)
                    page.screenshot(path=report_file('2175-action-log-before-viewport.png'))
                    with page.expect_response(lambda response: response.url.endswith(f'/undo/{action.id}')
                                              and response.request.method == 'POST') as response:
                        undo.click()
                    evidence['undo_http_status'] = response.value.status
                    expect(undo).to_have_count(0)
                    assert store.actions.get_action(action.id).status == 'undone'
                    evidence.update(
                        action_status=store.actions.get_action(action.id).status,
                        saved_keeper=[row[1] for row in store.playlists.get_playlist_tracks_with_meta(keeper.id)],
                        expected_keeper=expected, created=client.created,
                        provider_keeper=[track['videoId'] for track in client._tracks[keeper.provider_playlist_id]])
                    assert evidence['saved_keeper'] == evidence['provider_keeper'] == expected
                    page.screenshot(path=report_file('2175-action-log-after.png'), full_page=True)
                    page.screenshot(path=report_file('2175-action-log-after-viewport.png'))
                    page.get_by_role('navigation', name='Main navigation').get_by_role(
                        'link', name='Playlists', exact=True).click()
                    row = page.locator(f'tr[data-playlist-id="{keeper.id}"]:visible').first
                    row.locator('a.ptitle').click()
                    expect(page.locator('main h1')).to_have_text(keeper.title, timeout=30000)
                    expect(page.locator('#playlist-track-count')).to_have_text('31', timeout=30000)
                    evidence.update(
                        asset_version=page.locator('meta[name="app-asset-version"]').get_attribute('content'),
                        rendered_track_count=page.locator('#playlist-track-count').inner_text(),
                        saved_keeper=[row[1] for row in store.playlists.get_playlist_tracks_with_meta(keeper.id)],
                        expected_keeper=expected, created=client.created,
                        provider_keeper=[track['videoId'] for track in client._tracks[keeper.provider_playlist_id]])
                    page.screenshot(path=report_file('2175-restored-playlist.png'), full_page=True)
                    assert evidence['saved_keeper'] == evidence['provider_keeper'] == expected
                    assert len(client.created) == 1 and not evidence['errors']
        finally:
            report_file('completed-merge-undo-browser-review.json').write_text(json.dumps(evidence, indent=2) + '\n')
