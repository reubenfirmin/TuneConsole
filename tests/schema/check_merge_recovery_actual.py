"""Replay the saved Part Three incident with provider writes isolated from YouTube."""
from contextlib import closing
from copy import deepcopy
import json
from time import time

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.conftest import _track
from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from tests.test_merge_apply_order import MergeClient
from yt_playlist.core.store import Store
from yt_playlist.core import updatecheck
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_saved_part_three_apply(page, monkeypatch, tmp_path):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot containing the incident')
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path))
    monkeypatch.setattr(updatecheck, 'install_kind', lambda: 'dev')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev2052')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        candidates = [p for p in store.playlists.get_playlists() if p.title == 'Part Three']
        assert len(candidates) == 2
        keep = next(p for p in candidates if p.provider_playlist_id == 'PL7mxKem74eeHu2cG-8KJ9NoRPeBfO2WwR')
        source = next(p for p in candidates if p.id != keep.id)
        ids = f'{keep.id},{source.id}'
        draft = store.actions.get_draft(ids)
        assert draft is not None
        original = store.actions.merge_attempt(draft.id)
        before = json.loads(original.undo_json)['restored'][0]
        _, original_backup = store.actions.backups.reference(before['backup'])
        assert len(original_backup['tracks']) == len(before['prev']) == 31
        attempts = sorted((a for a in store.actions.get_actions() if a.kind == 'apply_merge'
                           and any(e.get('ytm') == keep.provider_playlist_id
                                   for e in json.loads(a.undo_json).get('restored', []))), key=lambda a: a.id)
        # The second, blocked Apply captured A after the first three additions.
        saved = json.loads(attempts[-1].undo_json)['restored'][0]
        _, backup = store.actions.backups.reference(saved['backup'])
        keeper_tracks = [t['remote'] for t in backup['tracks']]
        source_tracks = [_track(video, title, artist, duration or 200,
                                set_video_id=f'source-{i}')
                         for i, (_, video, title, artist, duration, _) in enumerate(
                             store.playlists.get_playlist_tracks_with_meta(source.id)) if video]
        client = MergeClient(playlists=[dict(playlistId=p.provider_playlist_id, title=p.title)
                                       for p in candidates],
                             tracks={keep.provider_playlist_id: deepcopy(keeper_tracks),
                                     source.provider_playlist_id: source_tracks})
        app = create_app(store, lambda: {keep.account_id: client}, now_fn=time, background_work=False)
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=0, log_level='warning'))
        with LiveServer(server):
            port = server.servers[0].sockets[0].getsockname()[1]
            base = f'http://127.0.0.1:{port}'
            page.set_viewport_size(dict(width=1440, height=1000))
            page.goto(f'{base}/playlists')
            page.get_by_role('button', name='Tools', exact=True).click()
            expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
            organizer = page.get_by_role('link', name='Playlist organizer', exact=True)
            expect(organizer).to_be_visible()
            organizer.click()
            review = page.locator(f'a[href^="/merge?ids={ids}&"]').first
            expect(review).to_be_visible()
            review.click()
            expect(page.locator('#merge-body')).to_be_visible()
            selected = page.locator('#merge-body tbody tr:not(.rowdel) .tk-t').all_text_contents()
            selected_videos = [json.loads(value)['value'].removeprefix('v:') for value in
                page.locator('#merge-body tbody input:checked').evaluate_all(
                    "inputs => inputs.map(input => input.getAttribute('hx-vals'))")]
            assert len(selected) == 34
            expect(page.get_by_text('A backup of any deleted playlist', exact=False)).to_have_count(0)
            expect(page.get_by_text("Apply isn't confirmed", exact=False)).to_have_count(0)
            page.screenshot(path=str(report_file('merge-2052-before-1440.png')), full_page=True)
            page.set_viewport_size(dict(width=1024, height=900))
            page.screenshot(path=str(report_file('merge-2052-before-1024.png')), full_page=True)
            with page.expect_response('**/merge/apply?*') as response:
                page.get_by_role('button', name='Apply', exact=True).click()
            assert response.value.status == 200
            page.wait_for_url('**/cleanup?**')
            expect(page.get_by_text('Merged into', exact=False)).to_be_visible()
            page.screenshot(path=str(report_file('merge-2052-complete.png')), full_page=True)
        resumed = store.actions.get_action(original.id)
        after = json.loads(resumed.undo_json)['restored'][0]
        assert after['backup'] == before['backup'] and after['prev'] == before['prev']
        assert client.deleted == [source.provider_playlist_id]
        # Two acknowledged additions are already saved under their requested IDs.
        # The third (Everyday) is saved as VLJ9hpO01PQ, while the editor selected
        # Sd8FBb89J_0. Matching names cannot prove those sources equivalent: repair
        # that one missing selection rather than replaying the original batch.
        assert client.added == [(keep.provider_playlist_id, ['Sd8FBb89J_0'])]
        assert store.playlists.get_playlist(source.id) is None
        assert store.actions.get_draft(ids) is None
        plan = json.loads(resumed.plan_json)
        final = [t.get('playlistVideoId') or t['videoId'] for t in client._tracks[keep.provider_playlist_id]]
        # The existing Signals occurrence retained its handle when YouTube
        # changed its source from _-3GiniuQJQ to VDzQYLgIO0Y.
        expected = ['VDzQYLgIO0Y' if video == '_-3GiniuQJQ' else video for video in selected_videos]
        assert final == expected == plan['videos']
        saved_final = [row[1] for row in store.playlists.get_playlist_tracks_with_meta(keep.id)]
        assert saved_final == expected
        _, retained_backup = store.actions.backups.reference(after['backup'])
        assert retained_backup == original_backup
        assert resumed.status == 'executed'
        report_file('merge-2052-recovery.json').write_text(json.dumps(dict(
            original_action=original.id, selected=selected, before_count=len(keeper_tracks),
            final_count=len(client._tracks[keep.provider_playlist_id]), additions=client.added,
            moves=len(client.edited), deletions=client.deleted,
            entry_point='Playlists > visible settled Tools > Playlist organizer > Part Three Review > Apply',
            displayed_selection=selected_videos, expected_order=expected,
            provider_order=final, saved_playlist_order=saved_final,
            original_backup_count=len(original_backup['tracks']),
            preserved_original_backup=after['backup'] == before['backup'],
            status=resumed.status, provider='Controlled replay; saved A response, local B membership'), indent=2))
