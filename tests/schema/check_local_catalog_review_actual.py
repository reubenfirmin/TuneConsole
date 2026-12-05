"""Inspect unresolved Local recording suggestions in a managed library snapshot."""
from contextlib import closing
import json
from pathlib import Path
import socket

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


@pytest.mark.browser
@pytest.mark.parametrize('population', ['current_library', 'controlled_one', 'controlled_several'])
def test_unresolved_local_file_shows_catalog_version_without_linking_it(page, monkeypatch, tmp_path, output_path, population):
    if population == 'current_library':
        path = managed_database()
        if path is None:
            pytest.skip('Requires a private managed library snapshot')
    else:
        path = tmp_path / 'controlled.db'
    store = Store(path)
    with closing(store.conn):
        store.init_schema()

        def artifact(name):
            destination = report_file(name) if population == 'current_library' else Path(output_path) / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            return destination

        if population != 'current_library':
            from yt_playlist.library.local_music import file_revision

            audio = tmp_path / 'Versioned Song.mp3'
            audio.write_bytes(b'controlled file; audio is not acquired by this browser check')
            store.tracks.publish_local_music({
                'folders': {str(tmp_path): {'available': True, 'indexed': True}}, 'files': {'controlled-local': {
                    'root': str(tmp_path), 'file': audio.name, 'revision': file_revision(audio.stat()),
                    'title': 'Versioned Song', 'artist': 'Fixture Artist', 'duration': 600, 'tagged': True}}}, 1)
            for index in range(1 if population == 'controlled_one' else 3):
                store.tracks.upsert_track(f'fixture{index:04d}', f'Versioned Song (Edit {index})', 'Fixture Artist',
                                          duration_s=180 + index, available=True,
                                          thumbnail='https://example.org/fixture-cover.jpg')
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
        app = create_app(store, dict, background_work=False)
        music = app.state.local_music
        choices = [(identity, review, candidate)
                   for identity in sorted(music.snapshot['files'])
                   if (review := music.identity_review(identity)) and review['match'] is None
                   for candidate in review['catalog_candidates']
                   if store.tracks.recording_for_source(identity) != candidate['recording_id']]
        artifact('catalog-review-population.json').write_text(json.dumps({
            'population': population, 'local_files': len(music.snapshot['files']),
            'unlinked_catalog_references': len(choices)}, indent=2) + '\n')
        if not choices and population == 'current_library':
            pytest.skip('Current library has no unresolved file with catalog references')
        assert choices, 'Controlled review fixture must exercise a real current catalog suggestion'
        # Prefer a longer reference with artwork for layout inspection.
        local, review, source = max(choices, key=lambda choice: (
            abs((choice[2]['duration'] or 0) - (choice[1]['file']['duration'] or 0)),
            bool(choice[2]['thumbnail'])))
        video_id, count = source['video_id'], len(review['catalog_candidates'])
        original = (store.tracks.recording_for_source(local), store.tracks.recording_for_source(video_id))

        def assert_separate():
            assert original[0] != original[1]
            assert (store.tracks.recording_for_source(local), store.tracks.recording_for_source(video_id)) == original

        artifact('catalog-review-selection.json').write_text(json.dumps({
            'local_id': local, 'video_id': video_id, 'file': review['file'],
            'candidate': source, 'candidate_count': count, 'recording_ids': original}, indent=2) + '\n')
        # The managed browser has no external artwork access. Keep the actual
        # catalog URL in the markup and supply pixels only for layout inspection.
        if source['thumbnail']:
            page.route(source['thumbnail'], lambda route: route.fulfill(
                status=200, content_type='image/svg+xml',
                body='<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160">'
                     '<rect width="160" height="160" fill="#3e5980"/>'
                     '<circle cx="80" cy="80" r="52" fill="#ddc58e"/></svg>'))
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            server = uvicorn.Server(uvicorn.Config(app, port=sock.getsockname()[1], log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                base = f'http://127.0.0.1:{sock.getsockname()[1]}'
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(base + '/library/local')
                page.locator(f'[hx-get="/library/local/{local}/review"]').click()
                association = page.locator('#local-recording-association')
                versions = association.get_by_role('list', name='Possible catalog versions')
                candidate = versions.get_by_role('listitem').filter(has=page.locator(f'a[href="/track/{video_id}"]'))
                page.screenshot(path=artifact('local-recording-review-top.png'))
                expect(association.locator('details.catalog-review-versions')).to_have_count(0)
                expect(association.get_by_role('heading', name=f'Compare YouTube videos ({count})')).to_be_visible()
                expect(versions.get_by_role('listitem')).to_have_count(count)
                expect(candidate).to_be_visible()
                expect(candidate.locator('details')).to_have_count(0)
                expect(candidate.locator('img')).to_have_count(int(bool(source['thumbnail'])))
                expect(candidate).to_contain_text(source['artist'])
                if source['duration'] and review['file']['duration']:
                    difference = abs(source['duration'] - review['file']['duration'])
                    if difference > 3:
                        direction = 'longer' if source['duration'] > review['file']['duration'] else 'shorter'
                        expect(candidate).to_contain_text(f'{difference // 60}:{difference % 60:02d} {direction} than the file')
                expect(association.get_by_text('checking alone does not link them.', exact=False)).to_have_count(0)
                expect(candidate.get_by_role('link', name=source['title'], exact=True)).to_be_visible()
                candidate.locator('.recording-candidate-art').hover()
                expect(candidate.get_by_role('button', name='Play ' + source['title'], exact=True)).to_have_css('opacity', '1')
                expect(candidate.locator('form')).to_have_count(0)
                expect(candidate.get_by_role('button')).to_have_count(1)
                assert review['match'] is None
                assert_separate()
                candidate.scroll_into_view_if_needed()
                page.screenshot(path=artifact('local-catalog-version-review.png'))
                for width in (1440, 1024):
                    page.set_viewport_size({'width': width, 'height': 1000})
                    association.screenshot(path=artifact(f'local-reference-dialog-{width}.png'))
                    assert_separate()
