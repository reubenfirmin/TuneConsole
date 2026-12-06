"""Reported Offshore mixes through background evidence and normal library search."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
from socket import socket
from time import perf_counter, time
from types import SimpleNamespace

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core.store import Store
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.library import track_detail
from yt_playlist.rec import catalog_work_grooming
from yt_playlist.repos import catalog_grooming, recording_library, recording_relationships, worker_settings
from yt_playlist.util.version_policy import VersionSelection
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_offshore_worker_links_and_renders_every_mix(page, monkeypatch):
    report = {'browser': page.context.browser.version}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        recordings = (1418, 16734, 16741)
        assert {row[0] for row in store.conn.execute(
            f'SELECT recording_id FROM ({recording_library.RECORDINGS_SQL}) '
            'WHERE recording_id IN (1418,16734,16741)')} == set(recordings)
        sources = [dict(row) for row in store.conn.execute('''
            SELECT id,recording_id,video_id,source_type,orig_title,orig_artist,album,duration_s,
                   video_type,artist_browse_id,album_browse_id FROM track_sources
            WHERE recording_id IN (1418,16734,16741) ORDER BY id
        ''')]
        identifiers = [tuple(row) for row in store.conn.execute(
            'SELECT * FROM recording_identifiers WHERE recording_id IN (1418,16734,16741) ORDER BY id')]
        playlists = [tuple(row) for row in store.conn.execute(
            'SELECT * FROM playlist_items WHERE recording_id IN (1418,16734,16741) ORDER BY playlist_id,position')]
        capture = json.loads((Path(__file__).parents[1] / 'fixtures/offshore_song_credits.json').read_text())
        by_video = {source['video_id']: source for source in capture['sources']}
        youtube = SimpleNamespace(get_song=lambda video: {'videoDetails': by_video[video]['details']},
            get_song_credits=lambda browse: by_video[browse.removeprefix('MPTC')]['credits'])

        def unavailable(*_, **__):
            raise IntegrationUnavailable('musicbrainz', 'Controlled MusicBrainz HTTP 503', time() + 3600)

        monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_candidates', unavailable)
        monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_details', unavailable)
        monkeypatch.setattr(catalog_grooming, 'BATCH_SIZE', 1)
        now = time()
        batches = []
        for recording in recordings:
            with store.conn.atomic():
                worker_settings.save(store.conn, catalog_grooming.WORK_STATE,
                    json.dumps({'metadata_search': True, 'cursor': recording - 1}))
            started = perf_counter()
            assert catalog_work_grooming._run_work_one(store, now, clients=lambda: {1: youtube})
            assert str(recording) in json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE))['retries']
            batches.append({'phase': 'writer evidence', 'recording': recording, 'seconds': perf_counter() - started})
        for recording in recordings:
            with store.conn.atomic():
                worker_settings.save(store.conn, catalog_grooming.STATE,
                    json.dumps({'version_cursor': recording - 1}))
            started = perf_counter()
            store.tracks.groom_catalog_batch(now)
            assert catalog_grooming._state(store.conn)['version_cursor'] == recording
            batches.append({'phase': 'local song sweep', 'recording': recording, 'seconds': perf_counter() - started})
        keys = dict(store.conn.execute('SELECT id,identity_key FROM recordings WHERE id IN (1418,16734,16741)'))
        policy = store.tracks.version_policy()
        common = set.intersection(*(set(policy['confirmed_memberships'][keys[recording]]) for recording in recordings))
        assert common
        assert len(keys) == 3 and len(set(keys.values())) == 3
        variants = {}
        for recording in recordings:
            source = next(source for source in sources if source['recording_id'] == recording and source['source_type'] == 'youtube')
            detail = store.tracks.recording_relationships(source['video_id'])
            variants[recording] = track_detail.variants(store, store.tracks.recording_detail(recording), detail)
            assert {row['recording_id'] for row in variants[recording]} >= set(recordings)
        selection = VersionSelection(policy)
        selected = [key for key in keys.values() if selection.take(key)]
        assert len(selected) == 1
        with closing(Store(path).conn) as reopened:
            assert recording_relationships.policy(reopened)['confirmed_memberships'] == policy['confirmed_memberships']

        monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
        app = create_app(store, dict, background_work=False)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        with socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            base = f'http://127.0.0.1:{port}'
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(base + '/artists', timeout=90000)
                for recording in recordings:
                    page.get_by_role('button', name='Search music…', exact=True).click()
                    dialog = page.locator('#music-search')
                    dialog.get_by_role('searchbox', name='Search music', exact=True).fill('offshore')
                    link = dialog.locator(f'#music-library-results a[href="/track/recording/{recording}"]').first
                    expect(link).to_be_visible(timeout=30000)
                    if recording == recordings[0]:
                        page.screenshot(path=report_file('2050-offshore-search.png'))
                    with page.expect_response(base + f'/track/recording/{recording}', timeout=90000) as response:
                        link.click()
                    assert response.value.ok
                    section = page.locator('#track-variants')
                    section.scroll_into_view_if_needed()
                    for member in recordings:
                        expect(section.locator(f'a[href="/track/recording/{member}"]').first).to_be_visible()
                    page.screenshot(path=report_file(f'2050-offshore-{recording}.png'), full_page=True)
                page.goto(base + '/model-admin#version-groups', timeout=90000)
                definition = page.get_by_role('dialog', name='Confirmed song versions', exact=True)
                expect(definition).to_be_visible()
                expect(definition).to_contain_text('dated title and its undated peer')
                page.screenshot(path=report_file('2050-version-model.png'), full_page=True)
                report['asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
        assert errors == []
        assert [dict(row) for row in store.conn.execute('''
            SELECT id,recording_id,video_id,source_type,orig_title,orig_artist,album,duration_s,
                   video_type,artist_browse_id,album_browse_id FROM track_sources
            WHERE recording_id IN (1418,16734,16741) ORDER BY id
        ''')] == sources
        assert [tuple(row) for row in store.conn.execute(
            'SELECT * FROM recording_identifiers WHERE recording_id IN (1418,16734,16741) ORDER BY id')] == identifiers
        assert [tuple(row) for row in store.conn.execute(
            'SELECT * FROM playlist_items WHERE recording_id IN (1418,16734,16741) ORDER BY playlist_id,position')] == playlists
        report.update(sources=sources, provider_capture=capture, worker_batches=batches,
            shared_groups=sorted(common), versions={key: [row['recording_id'] for row in rows] for key, rows in variants.items()},
            distinct_recordings_sources_metadata_identifiers_playlists_preserved=True,
            browser_errors=errors, entry_point='Artists > Search music > My library > each Offshore mix > Versions',
            selected_recording_keys=selected,
            source_hashes={name: hashlib.sha256(Path('src/yt_playlist', name).read_bytes()).hexdigest()
                           for name in ('repos/catalog_grooming.py', 'util/song_versions.py', 'core/sqlite_database.py')},
            limits='Private baseline; captured public YouTube metadata, controlled provider cursors and MusicBrainz outage. '
                   'Normal bounded song sweep, library search, Versions readers and routes. No installed writes or audio actions.')
        report_file('2050-offshore-versions.json').write_text(json.dumps(report, indent=2))
