"""Independent completion save and recovery through the rendered actual library."""
from contextlib import closing
import json
import socket
from time import monotonic

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core.store import Store
from yt_playlist.repos import catalog_grooming, worker_settings
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


def test_displayed_completion_refuses_a_later_version_and_refreshes(page, monkeypatch):
    report = {'entry_points': ['Playlists navigation', 'playlist link',
        'Complete this playlist Add', 'Refresh suggestions'], 'controlled_inputs': []}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    try:
        with closing(store.conn):
            store.init_schema()
            tracks = {row['recording_id']: dict(row) for row in store.conn.execute('''
                SELECT s.id,s.recording_id,s.video_id,s.orig_title title,s.orig_artist artist,
                       s.duration_s duration,r.identity_key key
                FROM track_sources s JOIN recordings r ON r.id=s.recording_id
                WHERE s.recording_id IN (3891,6783) AND s.source_type='youtube' ORDER BY s.id
            ''')}
            assert set(tracks) == {3891, 6783}
            with store.conn.atomic():
                worker_settings.save(store.conn, catalog_grooming.STATE, '{}')
            began = monotonic()
            while catalog_grooming._state(store.conn).get('next_at', 0) <= 10**12:
                assert monotonic() - began < 180, 'Private grooming setup did not finish'
                store.tracks.groom_catalog_batch(10**12)
            memberships = store.tracks.version_policy()['confirmed_memberships']
            destination = store.playlists.create_video_playlist(
                'Completion review', [tracks[3891], tracks[6783]], now=10**12)
            app = create_app(store, dict, background_work=False)
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
                server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port,
                                                     log_level='warning'))
                with LiveServer(server, sockets=[sock]):
                    base = f'http://127.0.0.1:{port}'
                    page.set_viewport_size({'width': 1440, 'height': 1000})
                    page.goto(base + '/setup')
                    page.locator('.topbar a[href="/playlists"]').click()
                    expect(page.get_by_role('heading', name='Playlists', exact=True)).to_be_visible()
                    page.locator('main').get_by_role('link', name='Completion review', exact=True).first.click()
                    expect(page.get_by_role('heading', name='Completion review', exact=True)).to_be_visible()
                    section = page.locator('.pl-suggest')
                    expect(section.get_by_role('heading', name='Complete this playlist')).to_be_visible()
                    inputs = section.locator('input[name="track"]')
                    assert inputs.count() > 1
                    offered = inputs.evaluate_all('(nodes) => nodes.map(node => JSON.parse(node.value))')
                    library = store.rec_query.library_songs()
                    offered_ids = [store.tracks.recording_for_source(row['videoId']) for row in offered]
                    offered_keys = [store.tracks.recording_detail(rid)['identity_key'] for rid in offered_ids]
                    pairs = [(index, row) for index, key in enumerate(offered_keys)
                        for row in library if row.get('video_id') and row['key'] != key and
                        set(memberships.get(row['key'], ())).intersection(memberships.get(key, ()))]
                    assert pairs, 'Real completion needs an offered song with another confirmed version'
                    stale_index, counterpart = pairs[0]
                    distinct_index = next(index for index in range(len(offered)) if index != stale_index)
                    stale, distinct = offered[stale_index], offered[distinct_index]
                    stale_tile = section.locator('.tile-suggest').filter(
                        has=page.get_by_role('link', name=stale['title'], exact=True))
                    valid_tile = section.locator('.tile-suggest').filter(
                        has=page.get_by_role('link', name=distinct['title'], exact=True))
                    section.scroll_into_view_if_needed()
                    page.screenshot(path=report_file('completion-before.png'), full_page=True)
                    with page.expect_response(lambda response: response.url.endswith(
                            f'/playlist/{destination}/add-tracks') and response.request.method == 'POST') as valid:
                        valid_tile.get_by_role('button', name='+ Add', exact=True).click()
                    assert valid.value.ok and not valid.value.headers.get('x-playlist-version-conflict')
                    expect(page.locator('#playlist-track-body tr[data-recording-id]')).to_have_count(3)
                    saved = store.playlists.device_playlist(destination)
                    assert [row['recording_id'] for row in saved['entries']] == [3891, 6783, offered_ids[distinct_index]]
                    # An ordinary manual Add in another client leaves the displayed suggestion intact.
                    manual = page.request.post(base + f'/playlist/{destination}/add-tracks', form={
                        'track': json.dumps({'videoId': counterpart['video_id'], 'title': counterpart['title'],
                            'artist': counterpart['artist'], 'duration': counterpart.get('duration')}),
                    })
                    assert manual.ok, manual.text()
                    before = store.playlists.device_playlist(destination)
                    counterpart_id = store.tracks.recording_for_source(counterpart['video_id'])
                    expected = [3891, 6783, offered_ids[distinct_index], counterpart_id]
                    assert [row['recording_id'] for row in before['entries']] == expected
                    with page.expect_response(lambda response: response.url.endswith(
                            f'/playlist/{destination}/add-tracks') and response.request.method == 'POST') as refused:
                        stale_tile.get_by_role('button', name='+ Add', exact=True).click()
                    assert refused.value.headers.get('x-playlist-version-conflict') == '1'
                    refusal_body = refused.value.text()
                    # The action replaces its song caption with the response.
                    # Find the response itself rather than the removed caption.
                    refused_tile = section.locator('.tile-suggest').filter(
                        has=page.get_by_role('button', name='Refresh suggestions', exact=True))
                    expect(refused_tile.get_by_role('status')).to_have_text(
                        'This playlist already has another version of a selected song. Refresh the suggestions.')
                    expect(refused_tile.get_by_role('button', name='Refresh suggestions', exact=True)).to_be_visible()
                    expect(refused_tile.get_by_role('button', name='Add anyway', exact=True)).to_have_count(0)
                    assert store.playlists.device_playlist(destination) == before
                    for width in (1440, 1024):
                        page.set_viewport_size({'width': width, 'height': 1000})
                        refused_tile.scroll_into_view_if_needed()
                        page.screenshot(path=report_file(f'completion-refused-{width}.png'), full_page=True)
                        refused_tile.screenshot(path=report_file(f'completion-refused-card-{width}.png'))
                    refused_tile.get_by_role('button', name='Refresh suggestions', exact=True).click()
                    expect(section.get_by_role('heading', name='Complete this playlist')).to_be_visible()
                    expect(section.get_by_role('status')).to_have_count(0)
                    expect(section.get_by_role('link', name=stale['title'], exact=True)).to_have_count(0)
                    assert store.playlists.device_playlist(destination) == before
                    page.screenshot(path=report_file('completion-refreshed.png'), full_page=True)
                    page.reload()
                    expect(page.locator('#playlist-track-body tr[data-recording-id]')).to_have_count(4)
                    assert store.playlists.device_playlist(destination) == before
                    page.screenshot(path=report_file('completion-reloaded.png'), full_page=True)
                    report.update(destination=destination, offered=list(zip(offered_ids, offered, strict=True)),
                        distinct_added=offered_ids[distinct_index], counterpart_added=counterpart_id,
                        refused=offered_ids[stale_index], saved_recordings=expected,
                        refusal_status=refused.value.status, refusal_headers=refused.value.headers,
                        refusal_body=refusal_body, refresh_excludes_stale_song=True)
        reopened = Store(path)
        with closing(reopened.conn):
            reopened.init_schema()
            assert [row['recording_id'] for row in
                reopened.playlists.device_playlist(destination)['entries']] == expected
            report['restart_preserves_saved_order'] = True
    finally:
        report_file('completion-stale-browser.json').write_text(json.dumps(report, indent=2))
