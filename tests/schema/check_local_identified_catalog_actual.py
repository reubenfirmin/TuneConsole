"""Run metadata catalog discovery for real previously untagged local recordings."""
from contextlib import closing
import json
import socket
from urllib.parse import urlencode

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.core.local_source_policy import source_available, verified_identification
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_identified_untagged_files_get_worker_catalog_references(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot and its read-only music mount')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
        app = create_app(store, dict, background_work=False)
        music = app.state.local_music
        monkeypatch.setattr(music, '_schedule_retry', lambda: None)
        monkeypatch.setattr(music, '_identify_audio', lambda *_args: pytest.fail('Identified audio must not be repeated'))
        monkeypatch.setattr(music, 'youtube', lambda: pytest.fail('No remote audio lookup'))
        # Complete older saved metadata before isolating the catalog-search phase.
        missing = [(identity, row) for identity, row, _ in music._pending_identification()
                   if not row.get('tagged') and verified_identification(row)
                   and 'release_details' not in row['identification']]
        if missing:
            from yt_playlist.providers import musicbrainz
            observations = report_file('identified-recording-responses.json')
            if not observations.exists():
                pytest.skip('Acquire MusicBrainz observations before replaying older saved identifications offline')
            recordings = json.loads(observations.read_text())['recordings']
            missing = [(identity, row) for identity, row in missing
                       if row['identification']['recording_id'] in recordings]
            with monkeypatch.context() as lookup:
                lookup.setattr(musicbrainz, 'recording_details', lambda reference, **_options: recordings[reference])
                music._identify(missing, music._identity_epoch)
            assert all('release_details' in music.snapshot['files'][identity]['identification']
                       for identity, _ in missing)
        pending = [(identity, row) for identity, row, _ in music._pending_identification()
                   if not row.get('tagged') and verified_identification(row)
                   and 'release_details' in row['identification']
                   and source_available(row, music.snapshot['folders'][row['root']])]
        assert pending, 'The actual library must contain already identified untagged local files'
        sources_before = [tuple(row) for row in store.conn.execute('SELECT id,recording_id FROM track_sources ORDER BY id')]
        changes_before = store.conn.total_changes
        searches = []
        original = store.tracks.local_catalog_review_candidates

        def search(descriptions, duration, **options):
            searches.append({'descriptions': descriptions, 'duration': duration, **options})
            return original(descriptions, duration, **options)

        monkeypatch.setattr(store.tracks, 'local_catalog_review_candidates', search)
        music._identify(pending, music._identity_epoch)
        assert len(searches) == len(pending)
        assert all(item['identified'] for item in searches)
        assert store.conn.total_changes == changes_before, 'Metadata discovery must only read the library'
        assert [tuple(row) for row in store.conn.execute('SELECT id,recording_id FROM track_sources ORDER BY id')] == sources_before
        reviewed = [(identity, music.identity_review(identity)) for identity, _ in pending]
        assert all(review['match'] and music.catalog['tracks'][identity]['available'] for identity, review in reviewed)
        choices = [(identity, review, candidate) for identity, review in reviewed
                   for candidate in review['catalog_candidates']]
        assert choices, 'Real identified metadata must find catalog references'
        report_file('identified-catalog-discovery.json').write_text(json.dumps({
            'identified_untagged_files': len(pending), 'worker_searches': searches,
            'files_with_references': sum(bool(review['catalog_candidates']) for _, review in reviewed),
            'references': {identity: review['catalog_candidates'] for identity, review in reviewed},
            'sources_unchanged': True, 'database_writes': store.conn.total_changes - changes_before,
        }, indent=2) + '\n')
        identity, review, candidate = max(choices, key=lambda item: (
            store.tracks.recording_for_source(item[0]) != item[2]['recording_id'], bool(item[2]['thumbnail'])))
        video = candidate['video_id']
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            server = uvicorn.Server(uvicorn.Config(app, port=sock.getsockname()[1], log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                base = f'http://127.0.0.1:{sock.getsockname()[1]}'
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(base + '/library/local?' + urlencode({'q': music.snapshot['files'][identity]['file']}))
                row = page.get_by_role('row').filter(has=page.locator(f'a[href="/track/{identity}"]'))
                row.get_by_role('button', name='More actions for ', exact=False).click()
                page.get_by_role('menuitem', name='Review identification').click()
                association = page.locator('#local-recording-association')
                expect(association).to_be_visible()
                expect(association.get_by_role('link', name=review['match']['title'] + ' · ' + review['match']['artist'])).to_be_visible()
                reference = association.get_by_role('list', name='Possible catalog versions').get_by_role('listitem').filter(
                    has=page.locator(f'a[href="/track/{video}"]'))
                expect(reference).to_be_visible()
                expect(reference).to_contain_text(candidate['title'])
                expect(reference).to_contain_text(candidate['artist'])
                expect(reference.locator('form')).to_have_count(0)
                expect(reference.get_by_role('button')).to_have_count(1)
                expect(reference.get_by_role('button', name='Play ' + candidate['title'], exact=True)).to_have_count(1)
                for width in (1440, 1024):
                    page.set_viewport_size({'width': width, 'height': 1000})
                    reference.scroll_into_view_if_needed()
                    association.screenshot(path=report_file(f'identified-local-catalog-{width}.png'))
                assert [tuple(row) for row in store.conn.execute('SELECT id,recording_id FROM track_sources ORDER BY id')] == sources_before
