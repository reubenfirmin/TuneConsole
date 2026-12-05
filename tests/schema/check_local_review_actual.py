"""Check the affected Local match dialog against a private actual-library snapshot."""
from contextlib import closing
import json
from pathlib import Path
import socket

import pytest
import uvicorn
from fastapi.testclient import TestClient
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.library import local_identification, local_music
from yt_playlist.providers import musicbrainz
from yt_playlist.web.app import create_app


REPORTED_FILES = ('Trentemøller - Moan (Trentemøller Dub Remix)', 'Sia - Chandelier')


def test_export_reported_filename_evidence():
    path = managed_database()
    if path is None:
        pytest.skip('Requires the private managed library')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        snapshot = store.tracks.load_local_music(0)
        rows = [row for row in snapshot['files'].values() if row.get('title') in REPORTED_FILES]
        assert len(rows) == 2
        report_file('saved-filename-evidence.json').write_text(json.dumps(rows, ensure_ascii=False, indent=2))


def test_moan_worker_uses_saved_comparisons_while_other_details_wait(monkeypatch):
    """Replay only the selected recording's provider response, leaving other reads unavailable."""
    path = managed_database()
    if path is None:
        pytest.skip('Requires the private managed library')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
        app = create_app(store, dict, background_work=False)
        music = app.state.local_music
        snapshot = music.snapshot
        files = {**snapshot.get('missing_files', {}), **snapshot['files']}
        rows = {identity: row for identity, row in files.items()
                if 'moan' in (row.get('title', '') + row.get('file', '')).casefold()}
        report_file('moan-worker-before.json').write_text(json.dumps(rows, ensure_ascii=False, indent=2))
        assert len(rows) == 2
        affected, row = next((identity, row) for identity, row in rows.items() if row['file'].endswith('.mp3'))
        missing, missing_row = next((identity, row) for identity, row in rows.items() if row['file'].endswith('.webm'))
        assert missing in snapshot['missing_files']
        assert missing not in snapshot['files']
        assert not missing_row.get('identification')
        candidate = next(candidate for candidate in row['identity_evidence']['candidates']
                         if candidate['recording_id'] == '926a46d9-52dc-4d0e-8693-ba894eeae3ba')
        assert candidate['metadata_status'] == 'ready'
        assert candidate['musicbrainz_duration'] == row['duration'] == 442
        requested = []
        release_id = '11111111-1111-4111-8111-111111111111'
        now = max(music.now(), snapshot.get('identity_retry', {}).get('musicbrainz', {}).get('at', 0))

        def details(reference, **_kwargs):
            requested.append(reference)
            if reference != candidate['recording_id']:
                raise IntegrationUnavailable('musicbrainz', 'HTTP 503', now + 3600)
            return {'id': reference, 'title': candidate['title'], 'length': 442000,
                    'artist-credit': [{'name': candidate['artist']}],
                    'first-release-date': candidate['year'], 'releases': [
                        {'id': release_id, 'title': 'Early Worx'}]}

        monkeypatch.setattr(musicbrainz, 'recording_details', details)
        monkeypatch.setattr(local_music.acoustid, 'configured', lambda _settings: True)
        monkeypatch.setattr(music, 'now', lambda: now)
        monkeypatch.setattr(music, '_schedule_retry', lambda: None)
        # --media-root mounts the owner's audio read-only. Keep the normal
        # physical-file check and admission; do not fabricate availability.
        assert music._file_current(Path(row['root']), row)
        admitted = {identity: pending for identity, pending, deadline in music._pending_identification()
                    if deadline is not None and deadline <= now}
        assert affected in admitted
        assert missing not in admitted
        music._identify([(affected, admitted[affected])], music._identity_epoch)
        saved = store.tracks.load_local_music(now)
        identified = saved['files'][affected]
        report_file('moan-worker-after.json').write_text(json.dumps({
            'file': identified, 'missing_file': saved['missing_files'][missing], 'requested': requested,
        }, ensure_ascii=False, indent=2))
        assert identified['identification']['recording_id'] == candidate['recording_id']
        assert identified['identification']['verified']
        assert identified['identification']['album'] == 'Early Worx'
        assert identified['identification']['release_references'] == [release_id]
        source = store.conn.execute('SELECT album,artwork_release_ids,artwork_status FROM track_sources '
                                    'WHERE local_id=?', (affected,)).fetchone()
        assert source['album'] == 'Early Worx'
        assert json.loads(source['artwork_release_ids']) == [release_id]
        assert source['artwork_status'] == 'retry'
        assert identified['identity_evidence']['reason'] == 'identified'
        assert any(other.get('metadata_retry_at', 0) > now
                   for other in identified['identity_evidence']['candidates']
                   if other['recording_id'] != candidate['recording_id'])
        assert saved['missing_files'][missing] == missing_row
        with TestClient(app) as client:
            response = client.get(f'/library/local/{affected}/review')
            assert response.status_code == 200
            assert f'data-identified-recording="{candidate["recording_id"]}"' in response.text


def test_reported_filename_selection_from_retained_actual_candidates(monkeypatch):
    """Check choices on the saved real fingerprints; no fresh provider verification."""
    path = managed_database()
    if path is None:
        pytest.skip('Requires the private managed library')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
        app = create_app(store, dict, background_work=False)
        files = app.state.local_music.snapshot['files']
        results = []
        for title, artist, wanted in [
            ('Trentemøller - Moan (Trentemøller Dub Remix)', 'Trentemøller', 'Moan (Trentemøller Dub Remix)'),
            ('Sia - Chandelier', 'Sia', 'Chandelier'),
        ]:
            row = next(row for row in files.values() if row.get('title') == title)
            evidence = row['identity_evidence']
            assert evidence['reason'] == 'ambiguous'
            selected = local_identification.filename_selection(evidence['candidates'], row)
            results.append({'file': title, 'selected': selected, 'candidates': evidence['candidates']})
            report_file('reported-filename-results.json').write_text(json.dumps(results, ensure_ascii=False, indent=2))
            assert selected['title'] == wanted
            assert selected['artist'] == artist
            if artist == 'Sia':
                assert selected['recording_id'] == '2155dea4-07c8-444e-9cf9-5406adb620aa'
            if artist == 'Trentemøller':
                fallback = [candidate for candidate in evidence['candidates']
                            if candidate['recording_id'] != selected['recording_id']]
                alternate = local_identification.filename_selection(fallback, row)
                assert alternate['title'] == 'Moan (Trentemoller Dub Remix)'
                assert alternate['artist'] == artist
                ordered = sorted(evidence['candidates'], key=lambda candidate:
                    local_identification.filename_candidate_rank(candidate, row) or (3, 3, float('inf')))
                assert [candidate['recording_id'] for candidate in ordered[:2]] == [
                    selected['recording_id'], alternate['recording_id']]


def test_reported_files_publish_identifications_from_saved_candidates(monkeypatch):
    """Replay provider details through the worker against a private actual-library snapshot."""
    path = managed_database()
    if path is None:
        pytest.skip('Requires the private managed library')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
        app = create_app(store, dict, background_work=False)
        music = app.state.local_music
        selected = {}
        for identity, row in music.snapshot['files'].items():
            if row.get('title') in REPORTED_FILES:
                selected[identity] = local_identification.filename_selection(
                    row['identity_evidence']['candidates'], row)
        assert len(selected) == 2
        details = {
            candidate['recording_id']: {
                'id': candidate['recording_id'],
                'title': candidate['title'],
                'length': round(candidate['musicbrainz_duration'] * 1000),
                'artist-credit': [{'name': candidate['artist']}],
                'disambiguation': candidate.get('disambiguation') or '',
                'first-release-date': candidate.get('year') or '',
                'releases': [
                    {'id': release_id, 'title': title}
                    for release_id, title in zip(candidate.get('release_ids', ()),
                                                 candidate.get('releases', ()))
                ],
            }
            for identity in selected
            for candidate in music.snapshot['files'][identity]['identity_evidence']['candidates']
        }
        monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: details[reference])
        monkeypatch.setattr(local_music.acoustid, 'configured', lambda _settings: True)
        # The managed database retains these real candidate rows, while the
        # container does not mount the owner's music folder. Replay saved
        # evidence without opening or checking the physical audio files.
        monkeypatch.setattr(local_music, 'source_available', lambda _row, _folder: True)
        monkeypatch.setattr(music, '_file_current', lambda _root, _row: True)
        admitted = {identity for identity, _row, _deadline in music._pending_identification()}
        assert selected.keys() <= admitted
        pending = [(identity, music.snapshot['files'][identity]) for identity in selected]
        retry_at = music.snapshot.get('identity_retry', {}).get('musicbrainz', {}).get('at', 0)
        if retry_at > music.now():
            monkeypatch.setattr(music, 'now', lambda: retry_at + 1)
        music._identify(pending, music._identity_epoch)
        with TestClient(app) as client:
            for identity, candidate in selected.items():
                row = music.snapshot['files'][identity]
                assert row['identification']['recording_id'] == candidate['recording_id']
                assert row['identity_evidence']['reason'] == 'identified'
                assert store.tracks.load_local_music(0)['files'][identity]['identification']['recording_id'] == candidate['recording_id']
                response = client.get(f'/library/local/{identity}/review')
                assert response.status_code == 200
                assert f'data-identified-recording="{candidate["recording_id"]}"' in response.text


def test_ambiguous_local_file_exposes_confirmable_recording(monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires the private managed library')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
        app = create_app(store, dict, background_work=False)
        music = app.state.local_music
        monkeypatch.setattr(music, '_schedule_retry', lambda: None)
        affected = next((identity for identity, row in music.snapshot['files'].items()
                         if row.get('title') == 'Trentemøller - Moan (Trentemøller Dub Remix)'), None)
        assert affected is not None
        assert not music.snapshot['files'][affected].get('identification')
        track = next(track for track in music.local_tracks() if track['id'] == affected)
        assert not track['identified'], track
        with TestClient(app) as client:
            response = client.get('/library/local?q=Moan&status=unidentified')
            assert f'hx-get="/library/local/{affected}/review"' in response.text, (
                response.status_code, response.url, response.text[:500])
        review = music.identity_review(affected)
        assert review['reason'] == 'ambiguous'
        assert review['review_candidates']
        review = {**review, 'review_candidates': review['review_candidates'][:1]}
        monkeypatch.setattr(music, 'identity_review', lambda _identity: review)
        with TestClient(app) as client:
            response = client.get(f'/library/local/{affected}/review')
        assert response.status_code == 200
        assert response.text.count('Confirm recording') == 1
        assert 'One recording to review' in response.text
        if review['catalog_candidates']:
            assert 'Compare YouTube videos' in response.text
        monkeypatch.setattr(music, 'identity_review',
                            lambda _identity: {**review, 'review_candidates': []})
        with TestClient(app) as client:
            unavailable = client.get(f'/library/local/{affected}/review')
        assert unavailable.status_code == 200
        assert 'No recording to confirm yet.' in unavailable.text
        assert 'Confirm recording' not in unavailable.text


@pytest.mark.browser
def test_current_ambiguous_local_review_render(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires the private managed library')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
        app = create_app(store, dict, background_work=False)
        music = app.state.local_music
        monkeypatch.setattr(music, '_schedule_retry', lambda: None)
        affected = next((identity for identity, row in music.snapshot['files'].items()
                         if row.get('title') == 'Trentemøller - Moan (Trentemøller Dub Remix)'), None)
        assert affected is not None
        assert not next(track['identified'] for track in music.local_tracks() if track['id'] == affected)
        review = music.identity_review(affected)
        assert review['reason'] == 'ambiguous' and review['review_candidates']
        monkeypatch.setattr(music, 'identity_review',
                            lambda _identity: {**review, 'review_candidates': review['review_candidates'][:1]})
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            server = uvicorn.Server(uvicorn.Config(app, port=sock.getsockname()[1], log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(f'http://127.0.0.1:{sock.getsockname()[1]}/library/local?q=Moan&status=unidentified')
                page.locator(f'[hx-get="/library/local/{affected}/review"]').click()
                association = page.locator('#local-recording-association')
                expect(association).to_be_visible()
                expect(association.get_by_role('button', name='Confirm recording')).to_have_count(1)
                expect(association).to_contain_text('One recording to review')
                page.screenshot(path=report_file('current-ambiguous-local-review.png'))
                page.set_viewport_size({'width': 1024, 'height': 768})
                expect(association).to_be_visible()
                page.screenshot(path=report_file('current-ambiguous-local-review-1024.png'))


@pytest.mark.browser
def test_moan_exact_titles_are_not_reported_as_different(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires the private managed library')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
        app = create_app(store, dict, background_work=False)
        music = app.state.local_music
        monkeypatch.setattr(music, '_schedule_retry', lambda: None)
        affected = next((identity for identity, row in music.snapshot['files'].items()
                         if row.get('title') == 'Trentemøller - Moan (Trentemøller Dub Remix)'), None)
        assert affected is not None
        review = music.identity_review(affected)
        exact = [candidate for candidate in review['review_candidates']
                 if candidate.get('title') == 'Moan (Trentemøller Dub Remix)']
        assert len(exact) == 2
        assert {candidate['artist'] for candidate in exact} == {
            'Trentemøller Featuring Ane Trolle', 'Trentemøller'}
        assert all('The title differs from this file.' not in candidate['differences']
                   for candidate in exact)
        other_versions = [candidate for candidate in review['review_candidates']
                          if candidate.get('title') == 'Moan (Trentemøller remix)']
        assert other_versions
        assert all('The title differs from this file.' in candidate['differences']
                   for candidate in other_versions)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            server = uvicorn.Server(uvicorn.Config(app, port=sock.getsockname()[1], log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.goto(f'http://127.0.0.1:{sock.getsockname()[1]}/library/local?q=Moan&status=unidentified')
                page.locator(f'[hx-get="/library/local/{affected}/review"]').click()
                association = page.locator('#local-recording-association')
                expect(association).to_be_visible()
                cards = association.locator('.recording-choice').filter(
                    has=page.get_by_text('Moan (Trentemøller Dub Remix)', exact=True))
                expect(cards).to_have_count(2)
                for card in cards.all():
                    expect(card).not_to_contain_text('The title differs from this file.')
                    expect(card.get_by_role('button', name='Confirm recording')).to_be_enabled()
                for width, height in [(1440, 1000), (1024, 768)]:
                    page.set_viewport_size({'width': width, 'height': height})
                    cards.first.scroll_into_view_if_needed()
                    page.screenshot(path=report_file(f'moan-title-comparison-{width}.png'))


@pytest.mark.browser
def test_current_moan_identification_renders_album_and_artwork(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires the private managed library')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
        app = create_app(store, dict, background_work=False)
        music = app.state.local_music
        identified = [(identity, row) for identity, row in music.snapshot['files'].items()
                      if row.get('file', '').endswith('.mp3') and 'Moan' in row.get('title', '')]
        assert len(identified) == 1
        identity, row = identified[0]
        assert row['identification']['recording_id'] == '926a46d9-52dc-4d0e-8693-ba894eeae3ba'
        track = next(track for track in music.local_tracks() if track['id'] == identity)
        assert track['identified'] and track['album'] == 'Early Worx'
        artwork = track['entry']['thumbnail']
        assert artwork and artwork.startswith('https://')
        url = '/library/local?q=Moan&status=identified'
        with TestClient(app, base_url='http://localhost') as client:
            response = client.get(url)
            assert response.status_code == 200
            assert 'Early Worx' in response.text and artwork in response.text
            audio = client.get(f'/local-audio/{identity}', headers={'Range': 'bytes=0-31'})
            assert audio.status_code == 206 and len(audio.content) == 32
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            server = uvicorn.Server(uvicorn.Config(app, port=sock.getsockname()[1], log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.route('https://cdn-images.dzcdn.net/**', lambda route: route.fulfill(
                    status=200, content_type='image/svg+xml',
                    body='<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40">'
                         '<rect width="40" height="40" fill="#b56a38"/></svg>'))
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(f'http://127.0.0.1:{sock.getsockname()[1]}{url}')
                table_row = page.locator('tr.srow').filter(has_text='Moan')
                expect(table_row).to_have_count(1)
                expect(table_row).to_contain_text('Early Worx')
                expect(table_row.locator(f'img[src="{artwork}"]')).to_have_count(1)
                page.screenshot(path=report_file('moan-identified-local-row-1440.png'))


@pytest.mark.browser
def test_sia_saved_candidate_cover_and_choices_render(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires the private managed library')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
        app = create_app(store, dict, background_work=False)
        music = app.state.local_music
        affected = next((identity for identity, row in music.snapshot['files'].items()
                         if row.get('title') == 'Sia - Chandelier'), None)
        assert affected is not None
        review = music.identity_review(affected)
        exact = [candidate for candidate in review['review_candidates']
                 if candidate.get('title') == 'Chandelier' and candidate.get('artist') == 'Sia']
        assert len(exact) >= 2
        covered = next(candidate for candidate in exact
                       if candidate.get('recording_id') == '2155dea4-07c8-444e-9cf9-5406adb620aa')
        assert covered['thumbnail'].startswith('https://coverartarchive.org/release/')
        if review['match']:
            assert review['match']['recording_id'] == covered['recording_id']
            url = '/library/local?q=Sia+Chandelier&status=identified'
            with TestClient(app) as client:
                response = client.get(url)
                assert response.status_code == 200
                assert covered['thumbnail'] in response.text
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                server = uvicorn.Server(uvicorn.Config(app, port=sock.getsockname()[1], log_level='warning'))
                with LiveServer(server, sockets=[sock]):
                    # The managed browser cannot fetch external artwork.
                    page.route('https://coverartarchive.org/**', lambda route: route.fulfill(
                        status=200, content_type='image/svg+xml',
                        body='<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40">'
                             '<rect width="40" height="40" fill="#b56a38"/></svg>'))
                    page.set_viewport_size({'width': 1440, 'height': 1000})
                    page.goto(f'http://127.0.0.1:{sock.getsockname()[1]}{url}')
                    row = page.locator('tr.srow').filter(has_text='Chandelier')
                    expect(row).to_have_count(1)
                    expect(row.locator(f'img[src="{covered["thumbnail"]}"]')).to_have_count(1)
                    page.screenshot(path=report_file('sia-identified-local-row-1440.png'))
            return
        with TestClient(app) as client:
            response = client.get(f'/library/local/{affected}/review')
            assert response.status_code == 200
            assert covered['thumbnail'] in response.text
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            server = uvicorn.Server(uvicorn.Config(app, port=sock.getsockname()[1], log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                # This managed browser has no internet; retain the saved URL
                # and substitute pixels only for checking the rendered slot.
                page.route('https://coverartarchive.org/**', lambda route: route.fulfill(
                    status=200, content_type='image/svg+xml',
                    body='<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40">'
                         '<rect width="40" height="40" fill="#b56a38"/></svg>'))
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(f'http://127.0.0.1:{sock.getsockname()[1]}/library/local')
                page.locator(f'[hx-get="/library/local/{affected}/review"]').click()
                association = page.locator('#local-recording-association')
                expect(association).to_be_visible()
                report_file('sia-candidate-review.html').write_text(association.inner_html())
                page.screenshot(path=report_file('sia-candidate-review-1440.png'))
                expect(association.locator(f'img[src="{covered["thumbnail"]}"]')).to_have_count(1)
                for candidate in exact:
                    card = association.locator('li.recording-choice').filter(has=page.locator(
                        f'a[href="https://musicbrainz.org/recording/{candidate["recording_id"]}"]'))
                    expect(card).to_have_count(1)
                    expect(card.get_by_role('button', name='Confirm recording')).to_be_visible()
