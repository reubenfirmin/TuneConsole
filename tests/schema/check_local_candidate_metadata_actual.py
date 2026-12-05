"""Acquire real candidate details, then replay them in a private library snapshot.

This is an opt-in investigation, outside ordinary test discovery. Acquisition
uses the public MusicBrainz IAO and never opens the installed library. The
managed replay reads that observation file from its chosen report directory.
"""
from contextlib import closing
import json
from pathlib import Path
import socket
import time

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.library import local_identification
from yt_playlist.providers import musicbrainz
from yt_playlist.web.app import create_app


REFERENCES = ('b7139e14-42ff-48d6-b5db-76feffd869c3', 'cde0327b-f798-4bf3-8542-b5ea5f065931',
              '62c77b92-68b8-4e87-a58c-932be28f63b2', 'd557d9a8-5d03-4b8a-af1d-5bd984f4df83')
OBSERVATIONS = Path('/tmp/local-1692-candidate-comparison/candidate-details.json')


def test_acquire_candidate_details():
    assert managed_database() is None, 'Acquisition runs separately from offline library checks'
    observations = {'captured_at': time.time(), 'source': 'MusicBrainz recording_details IAO',
                    'recordings': {reference: musicbrainz.recording_details(reference)
                                   for reference in REFERENCES}}
    assert all(row['id'] == reference for reference, row in observations['recordings'].items())
    OBSERVATIONS.parent.mkdir(parents=True, exist_ok=True)
    OBSERVATIONS.write_text(json.dumps(observations, indent=2) + '\n')
    print({reference: {'title': row['title'], 'length': row.get('length'),
                      'releases': [release['title'] for release in row.get('releases', ())]}
           for reference, row in observations['recordings'].items()})


def test_actual_candidate_comparison(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library and acquired provider details')
    observations = json.loads(report_file('candidate-details.json').read_text())
    monkeypatch.setattr(musicbrainz, 'recording_details',
                        lambda reference, **_kwargs: observations['recordings'][reference])
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        snapshot = store.tracks.load_local_music(time.time())
        before = [tuple(row) for row in store.conn.execute(
            'SELECT local_id,recording_id FROM track_sources WHERE source_type=\'local\' ORDER BY id')]
        unresolved = {identity: row for identity, row in snapshot['files'].items()
                      if row.get('identity_evidence', {}).get('reason') == 'ambiguous'}
        assert len(unresolved) == 2
        for identity, row in unresolved.items():
            snapshot['files'][identity] = {**row, **local_identification.describe_candidates(
                row['identity_evidence'], store=store)}
        store.tracks.publish_local_music(snapshot, time.time())
        assert before == [tuple(row) for row in store.conn.execute(
            'SELECT local_id,recording_id FROM track_sources WHERE source_type=\'local\' ORDER BY id')]
        app = create_app(store, dict, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            server = uvicorn.Server(uvicorn.Config(app, port=sock.getsockname()[1], log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                base = f'http://127.0.0.1:{sock.getsockname()[1]}'
                page.set_viewport_size({'width': 1440, 'height': 1000})
                results = []
                for number, (identity, row) in enumerate(unresolved.items(), 1):
                    page.goto(base + '/library/local')
                    # Titles are normal recording links, with file identification in its own control.
                    button = page.locator(f'[hx-get="/library/local/{identity}/review"]')
                    expect(button).to_be_visible()
                    button.click()
                    association = page.locator('#local-recording-association')
                    expect(association.get_by_role('heading', name='This file')).to_be_visible()
                    expect(association.get_by_role('listitem')).to_have_count(2)
                    expect(association).to_contain_text('Its score cannot tell us which name is correct.')
                    expect(association).to_contain_text('The title differs from this file.')
                    candidates = app.state.local_music.identity_review(identity)['evidence']['candidates']
                    assert all(candidate['metadata_status'] == 'ready' for candidate in candidates)
                    conflicts = [candidate for candidate in candidates if candidate['duration_conflict']]
                    assert len(conflicts) == 1
                    expect(association.get_by_role('button', name='Confirm recording', exact=True)).to_have_count(1)
                    expect(association).to_contain_text('The length does not match this file.')
                    blocked = page.request.post(base + f'/track/{identity}/recording-review/confirm', form={
                        'token': app.state.local_music.identity_review(identity)['token'],
                        'recording': conflicts[0]['recording_id'],
                    })
                    assert blocked.ok
                    assert app.state.local_music.identity_review(identity)['match'] is None
                    results.append({'file': row['file'], 'candidates': candidates})
                    page.screenshot(path=report_file(f'candidate-review-{number}-1440.png'), full_page=True)
                    association.screenshot(path=report_file(f'candidate-comparison-{number}.png'))
                assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
                report_file('candidate-comparisons.json').write_text(json.dumps(results, indent=2) + '\n')
