"""Independent named-pair review through rendered Versions and Home's save action."""
from contextlib import closing
from copy import deepcopy
import json
from socket import socket
from time import time

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from tests.schema.check_columbia_versions_actual import (
    test_columbia_versions_across_albums_reach_preview_and_saved_mix as prepare_columbia,
)
from tests.schema.check_gala_versions_actual import (
    test_gala_writer_evidence_reaches_versions_preview_and_saved_mix as prepare_gala,
)
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.rec import home_cards, recipes
from yt_playlist.rec.surfaces import ForYouItem
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_named_versions_and_normal_home_save(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    # Establish both relationships through the bounded worker paths. Gala uses
    # the retained public provider capture and a controlled MusicBrainz outage.
    prepare_gala(monkeypatch)
    prepare_columbia(monkeypatch)
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        before = [tuple(row) for row in store.conn.execute(
            'SELECT playlist_id,position,recording_id,track_source_id FROM playlist_items '
            'WHERE playlist_id IN (959,960) ORDER BY playlist_id,position')]
        sources = [dict(row) for row in store.conn.execute('''
            SELECT r.id,r.identity_key,s.video_id,s.orig_title,s.orig_artist,s.album
            FROM recordings r JOIN track_sources s ON s.recording_id=r.id
            WHERE s.video_id IN ('GUPawrbV1U4','CLWX8yBYfzI','Qvu033SBMYU','bPj-4GmqGME')
            ORDER BY r.id
        ''')]
        assert {row['id'] for row in sources} == {854, 5807, 1429, 2091}
        items = [ForYouItem(row['orig_title'], row['orig_artist'], row['album'], row['video_id'],
                           None, 1, 'most-played', row['identity_key'], 'comfort') for row in sources]
        monkeypatch.setattr(recipes, 'roll_recipe', lambda *args, **kwargs: {
            'facets': {}, 'journey': 'shuffle', 'dj': {'seed': 1}})
        proto = home_cards._carded(store, 'comfort', 'Comfort listening', items,
                                  now=time(), version_policy=store.tracks.version_policy())
        assert len(proto['tracks']) == 2
        proto['experiment_id'] = home_cards.experiment_id(proto)
        # Control the offered workload, retaining the production version filter,
        # HTTP projection, rendered preview, browser action and save command.
        ready = home_cards.CardsResult([proto], [{'proto': proto, 'pool': None}],
                                       None, None, [], [], 0, None)
        monkeypatch.setattr(home_cards.HomeCards, 'cards', lambda *_: deepcopy(ready))
        monkeypatch.setattr(home_cards.HomeCards, 'audit', lambda *_, **__: None)
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
        account = store.accounts.get_master_account().id
        provider = FakeClient()
        app = create_app(store, lambda: {account: provider}, background_work=False)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        with socket() as sock:
            sock.bind(('127.0.0.1', 0))
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1',
                                                   port=sock.getsockname()[1], log_level='warning'))
            base = f'http://127.0.0.1:{sock.getsockname()[1]}'
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 900})
                for playlist, recording, pair in ((959, 854, (854, 5807)), (960, 1429, (1429, 2091))):
                    # Start on the existing incident playlist, then follow its
                    # visible song link; Versions introduces no navigation control.
                    page.goto(f'{base}/playlist/{playlist}')
                    link = page.locator(f'main a[href="/track/recording/{recording}"]').first
                    expect(link).to_be_visible(timeout=30000)
                    link.click()
                    versions = page.get_by_role('heading', name='Versions', exact=True)
                    expect(versions).to_be_visible()
                    section = page.locator('#track-variants')
                    section.scroll_into_view_if_needed()
                    for member in pair:
                        expect(section.locator(f'a[href="/track/recording/{member}"]').first).to_be_visible()
                    page.screenshot(path=report_file(f'versions-{recording}.png'), full_page=True)
                page.goto(base + '/')
                page.get_by_role('tab', name='Mix tapes', exact=True).click()
                card = page.locator('#gen-comfort')
                expect(card).to_be_visible(timeout=30000)
                card.locator('.gen-concept').click()
                expect(card.locator('.gen-list > li')).to_have_count(2)
                offered = card.locator('[data-tracks]').evaluate('el => JSON.parse(el.dataset.tracks)')
                names = card.locator('.gen-list').inner_text()
                assert 'Columbia' in names and 'Freed From Desire' in names
                page.screenshot(path=report_file('named-mix-preview.png'), full_page=True)
                with page.expect_response(lambda reply: reply.url.endswith('/home/generate')) as response:
                    card.get_by_role('button', name='Save and play this mix', exact=True).click()
                result = response.value
                assert result.status == 200
                saved = result.json()
                assert saved['added'] == 2
                playlist_url = saved['playlist_url']
                pid = int(playlist_url.rstrip('/').split('/')[-1])
                persisted = [dict(row) for row in store.conn.execute(
                    'SELECT recording_id,track_source_id FROM playlist_items '
                    'WHERE playlist_id=? ORDER BY position', (pid,))]
                assert len(persisted) == 2
                ids = {row['recording_id'] for row in persisted}
                assert len(ids & {854, 5807}) == 1 and len(ids & {1429, 2091}) == 1
                page.goto(base + playlist_url)
                expect(page.locator('#playlist-track-body > tr')).to_have_count(2)
                page.screenshot(path=report_file('named-mix-saved.png'), full_page=True)
                page.goto(base + '/model-admin#version-groups')
                definition = page.get_by_role('dialog', name='Confirmed song versions', exact=True)
                expect(definition).to_be_visible()
                expect(definition).to_contain_text('album names and release IDs')
                expect(definition).to_contain_text('writers')
                page.screenshot(path=report_file('song-version-model.png'), full_page=True)
                assert before == [tuple(row) for row in store.conn.execute(
                    'SELECT playlist_id,position,recording_id,track_source_id FROM playlist_items '
                    'WHERE playlist_id IN (959,960) ORDER BY playlist_id,position')]
                assert errors == []
                report_file('named-pair-browser.json').write_text(json.dumps({
                    'offered': offered, 'save_response': saved, 'persisted': persisted,
                    'incident_playlists_preserved': True, 'browser_errors': errors,
                    'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
                    'browser_version': page.context.browser.version,
                    'limits': 'Private current-source app. Captured Gala provider replies, controlled '
                              'work cursors and four-record candidate workload; fake connected provider; '
                              'no installed changes or actual audio. Playback confirmation is separate.',
                }, indent=2))
