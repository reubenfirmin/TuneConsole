"""Regression coverage for the Spotify import batch (#2353, #2364-#2370, #2377-#2379, #2382)."""
from contextlib import contextmanager
import io
import json
import time
import urllib.error
import zipfile

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient, _track
from tests.home_fixture_support import home_page_bytecode, without_metadata_providers
from yt_playlist.controllers.recording_matching import RecordingMatcher
from yt_playlist.core import recording_matching
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.library.spotify_data import import_spotify_data, prepare_streaming_history
from yt_playlist.library.spotify_library import (
    find_album_candidates,
    import_spotify_library,
    load_spotify_library,
    prepare_spotify_library,
)
from yt_playlist.library.spotify_transfer_policy import failure_rows
from yt_playlist.providers import musicbrainz, spotify
from yt_playlist.rec import catalog_work_grooming, spotify_source_resolution
from yt_playlist.repos import catalog_query, recording_library
from yt_playlist.util.music_catalog import song as catalog_song, source_fields
from yt_playlist.web import app as webapp


@pytest.fixture(scope='session')
def _pristine_current_schema(_pristine_empty_schema):
    return _pristine_empty_schema


def _zip(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w') as archive:
        for name, value in files.items():
            archive.writestr(name, json.dumps(value))
    return out.getvalue()


class _FakeHTTPResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, _cap=None):
        return self.body


@contextmanager
def _web_client(store, clients, monkeypatch, home_page_bytecode, *, now=1000.0):
    from fastapi import APIRouter
    from yt_playlist.web.routes import app_update, audio_vibes, home, playlists, setup

    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [
        module.build(ctx) for module in (app_update, audio_vibes, home, playlists, setup)
    ])
    monkeypatch.setattr(webapp, 'build_bridge_route', lambda ctx: APIRouter())
    monkeypatch.setattr(webapp, '_install_idle_shutdown', lambda *args: None)
    monkeypatch.setattr(spotify, 'track_metadata', lambda uri: None)
    templates = webapp.Jinja2Templates

    def compiled_templates(*args, **kwargs):
        result = templates(*args, **kwargs)
        result.env.bytecode_cache = home_page_bytecode
        return result

    monkeypatch.setattr(webapp, 'Jinja2Templates', compiled_templates)
    app = webapp.create_app(store, lambda: clients, now_fn=lambda: now, background_work=False)
    with TestClient(app) as client:
        yield client, app


def test_2364_search_pagetype_credits_are_sanitized_during_transfer():
    raw_track = {
        **_track('yt-pagetype', 'Blue Sky', 'ELO', dur=210),
        'artists': [
            {'name': 'ELO', 'id': 'UC123', 'pageType': 'MUSIC_PAGE_TYPE_ARTIST'},
            {'name': 'Jeff Lynne', 'pageType': 'MUSIC_PAGE_TYPE_ARTIST'},
        ],
    }
    normalized = catalog_song(raw_track)
    fields = source_fields(raw_track)
    assert all('pageType' not in person for person in normalized['credits'])
    assert all('pageType' not in person for person in fields['credits'])


def test_2365_deleted_local_playlist_reimports_without_unique_conflict(store):
    iid = store.accounts.upsert_account('main', None, True)
    song = _track('yt1', 'Song', 'Artist', dur=180, album='Record')
    remote = FakeClient(search_results=[song], catalog={'yt1': song})
    raw = _zip({'Playlist1.json': {'playlists': [{
        'name': 'Reimportable', 'description': None,
        'items': [{'track': {'trackName': 'Song', 'artistName': 'Artist',
                             'albumName': 'Record', 'trackUri': 'spotify:track:1'}}],
    }]}})
    first = import_spotify_library(store, raw, remote, iid, 100)
    assert first['playlists_imported'] == 1
    created_pid = store.playlists.repository.list_device_playlists()[0]['id']
    store.conn.execute('UPDATE playlists SET is_current=0 WHERE id=?', (created_pid,))
    store.conn.commit()
    second = import_spotify_library(store, raw, remote, iid, 200)
    assert second['playlists_imported'] == 1
    assert len(store.playlists.get_playlists()) == 1


def test_2366_newly_failed_playlist_additions_report_failure_not_resumed(store, monkeypatch):
    iid = store.accounts.upsert_account('main', None, True)
    song1 = _track('v1', 'One', 'Artist', dur=180)
    song2 = _track('v2', 'Two', 'Artist', dur=180)

    class PartialFailureClient(FakeClient):
        def __init__(self):
            super().__init__(catalog={'v1': song1, 'v2': song2})
            self.enable_two = False

        def search(self, query, filter='songs', **options):
            if filter == 'songs' and 'One' in query:
                return [song1]
            if filter == 'songs' and 'Two' in query:
                return [song2] if self.enable_two else []
            return []

    remote = PartialFailureClient()
    raw = _zip({'Playlist1.json': {'playlists': [{
        'name': 'Growing Mix', 'description': None,
        'items': [
            {'track': {'trackName': 'One', 'artistName': 'Artist', 'trackUri': 'spotify:track:1'}},
            {'track': {'trackName': 'Two', 'artistName': 'Artist', 'trackUri': 'spotify:track:2'}},
        ],
    }]}})
    first = import_spotify_library(store, raw, remote, iid, 100)
    assert first['tracks_imported'] == 1 and first['tracks_unmatched'] == 1

    remote.enable_two = True
    def fail_local_addition(*args, **options):
        raise RuntimeError('local write failed')

    monkeypatch.setattr(store.playlists, 'save_import_selection', fail_local_addition)
    second = import_spotify_library(store, raw, remote, iid, 200)
    assert second['playlists_failed'] == 1
    playlist_entry = second['details']['playlists'][0]
    assert playlist_entry['status'] == 'failed'
    assert playlist_entry['tracks_unmatched'] == 1
    assert second['details']['unmatched_tracks'][0]['title'] == 'Two'


def test_2367_failed_playlist_in_csv_and_transient_metadata_not_cached(store, monkeypatch):
    parsed = {'playlists': [{'name': 'Mix', 'tracks': [
        {'title': 'Song A', 'artist': 'Artist', 'album': 'Alb',
         'uri': 'spotify:track:fail', 'url': 'https://open.spotify.com/track/fail'},
    ]}], 'albums': []}
    monkeypatch.setattr(spotify, 'track_metadata', lambda uri: (_ for _ in ()).throw(IntegrationUnavailable('down')))
    prepared = prepare_spotify_library(parsed, FakeClient(), store=store)
    row = prepared['playlists'][0]['resolution'][0]
    assert row['status'] == 'lookup_failed'

    report = {
        'playlists_imported': 0, 'playlists_failed': 1, 'playlists_skipped': 0,
        'tracks_imported': 0, 'tracks_unmatched': 0, 'albums_imported': 0, 'albums_unmatched': 0,
        'details': {'playlists': [{'name': 'Broken', 'status': 'failed', 'reason': 'transfer_failed',
                                   'tracks_found': 3, 'tracks_added': 0, 'tracks_unmatched': 0}],
                    'albums': [], 'unmatched_tracks': []},
    }
    rows = failure_rows(report)
    assert len(rows) == 1 and rows[0]['kind'] == 'Playlist' and rows[0]['title'] == 'Broken'
    from yt_playlist.library.spotify_transfer_policy import pending
    assert pending(report)


def test_2367_foreground_musicbrainz_ignores_stale_background_cooldown(store, monkeypatch):
    store.enrichment_state.defer_integration('musicbrainz', now=1000.0, retry_after=5000.0, error='bg outage')
    monkeypatch.setattr(musicbrainz._iao, 'now', lambda: 1050.0)
    monkeypatch.setattr(musicbrainz._iao, 'open', lambda req, timeout=20: _FakeHTTPResponse(json.dumps({'recordings': []}).encode()))
    with musicbrainz.access(store, foreground=False):
        with pytest.raises(IntegrationUnavailable):
            musicbrainz.recording_candidates('Song', 'Artist')
    # Foreground import access proceeds instead of aborting on stale background wait.
    with musicbrainz.access(store, foreground=True):
        assert musicbrainz.recording_candidates('Song', 'Artist') == []


def test_2368_single_spotify_connection_blip_retries_without_outage(store, monkeypatch):
    calls = []
    entity_html = (
        '<script id="__NEXT_DATA__" type="application/json">'
        + json.dumps({'props': {'pageProps': {'state': {'data': {'entity': {
            'type': 'track', 'name': 'Song',
            'artists': [{'name': 'Artist'}], 'duration': 180000,
        }}}}}})
        + '</script>'
    ).encode()

    def fake_urlopen(req, timeout=8):
        calls.append(req.full_url)
        if len(calls) == 1:
            raise urllib.error.URLError('transient reset')
        return _FakeHTTPResponse(entity_html)

    monkeypatch.setattr(spotify._iao, 'open', fake_urlopen)
    with spotify.access(store):
        data = spotify.track_metadata('spotify:track:blip123')
    assert data is not None and data['duration_s'] == 180.0
    assert len(calls) == 2
    assert store.enrichment_state.integration_cooldown('spotify') is None


def test_2369_album_discography_fallback_and_regional_matching():
    class DiscogClient(FakeClient):
        def search(self, query, filter='songs', **options):
            if filter == 'artists' and 'Rare Artist' in query:
                return [{'browseId': 'UC-rare', 'artist': 'Rare Artist'}]
            return []

        def get_artist(self, browse_id):
            return {'albums': {'results': [{'browseId': 'MPRE-rare', 'title': 'Hidden Debut'}]}}

        def get_artist_albums(self, channel_id, params):
            return []

        def get_album(self, browse_id):
            return {
                'title': 'Hidden Debut (Deluxe Edition)',
                'artists': [{'name': 'Rare Artist'}, {'name': 'Featured Guest'}],
                'tracks': [
                    {'videoId': 'v1', 'title': 'Intro', 'artists': [{'name': 'Rare Artist'}], 'duration_seconds': None},
                    {'videoId': 'v2', 'title': 'Main Song', 'artists': [{'name': 'Rare Artist'}], 'duration_seconds': 200},
                ],
                'audioPlaylistId': 'OLAK-rare',
            }

    candidates = find_album_candidates(DiscogClient(), {'title': 'Hidden Debut', 'artist': 'Rare Artist'})
    assert any(c['browse_id'] == 'MPRE-rare' for c in candidates)


def test_2370_summary_first_report_and_retry_unfinished(store, monkeypatch, home_page_bytecode):
    from yt_playlist.util import retry as retry_util
    monkeypatch.setitem(retry_util.with_retry.__kwdefaults__, 'sleep', lambda _seconds: None)
    monkeypatch.setitem(retry_util.with_retry.__kwdefaults__, 'base_delay', 0.0)
    iid = store.accounts.upsert_account('main', None, True)
    song1 = _track('yt1', 'Keep Song', 'Artist', dur=180)
    song2 = _track('yt2', 'Retry Song', 'Artist', dur=200)

    class RetryableClient(FakeClient):
        def __init__(self):
            super().__init__(catalog={'yt1': song1, 'yt2': song2}, albums={
                'MPRE1': {'title': 'Retry Album', 'artists': [{'name': 'Alb Artist'}],
                          'audioPlaylistId': 'OLAK1', 'type': 'Album', 'tracks': [song2]},
            })
            self.fail_searches = True

        def search(self, query, filter='songs', **options):
            if filter == 'songs' and 'Keep Song' in query:
                return [song1]
            if self.fail_searches and 'Retry' in query:
                raise TimeoutError('temporary search failure')
            if filter == 'songs' and 'Retry Song' in query and not self.fail_searches:
                return [song2]
            if filter == 'albums' and 'Retry Album' in query and not self.fail_searches:
                return [{'browseId': 'MPRE1', 'title': 'Retry Album', 'artists': [{'name': 'Alb Artist'}]}]
            return []

        def rate_playlist(self, playlist_id, rating):
            pass

    remote = RetryableClient()
    raw = _zip({
        'Playlist1.json': {'playlists': [{
            'name': 'Mixed List', 'description': None,
            'items': [
                {'track': {'trackName': 'Keep Song', 'artistName': 'Artist', 'trackUri': 'spotify:track:1'}},
                {'track': {'trackName': 'Retry Song', 'artistName': 'Artist', 'trackUri': 'spotify:track:2'}},
                {'track': {'trackName': 'Missing Forever', 'artistName': 'Nobody', 'trackUri': 'spotify:track:3'}},
            ],
        }]},
        'YourLibrary.json': {'albums': [{'artist': 'Alb Artist', 'album': 'Retry Album', 'uri': 'spotify:album:1'}], 'tracks': []},
    })
    with _web_client(store, {iid: remote}, monkeypatch, home_page_bytecode) as (client, app):
        parsed = load_spotify_library(raw)
        token = app.state.ctx._spotify_transfer.selection(parsed)['selection_token']
        assert client.post('/import/spotify-library/start', data={
            'selection_token': token, 'identity_id': iid, 'playlist_index': '0', 'include_albums': 'on',
        }).status_code == 200
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not app.state.ctx._spotify_transfer.reports.running:
                break
            time.sleep(0.01)
        page = client.get('/import/spotify-library/report', follow_redirects=False)
        assert page.status_code == 303 and page.headers['location'] == '/setup?tab=import'
        assert app.state.ctx._spotify_transfer.reports.current()['status'] == 'queued'

        remote.fail_searches = False
        app.state.ctx._spotify_transfer.resume()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not app.state.ctx._spotify_transfer.reports.running:
                break
            time.sleep(0.01)
        after = app.state.ctx._spotify_transfer.reports.current()
        assert after['status'] == 'done' and after['report']['albums_imported'] == 1
        page = client.get('/import/spotify-library/report')
        assert 'Mixed List' in page.text and 'Missing Forever' in page.text
        assert 'Retry Song' not in page.text and 'Retry unfinished items' not in page.text
        assert 'Needs retry' not in page.text and 'import-track-list' not in page.text
        assert after['report']['playlists_partial'] == 1 and after['report']['playlists_imported'] == 0
        assert after['report']['tracks_imported'] == 2


def test_2378_mbid_dedupe_collapses_select_and_merges_in_grooming(store):
    store.accounts.upsert_account('main', None, True)
    e1 = store.tracks.upsert_track('vid1', 'Track', 'Artist', 'Album', 200)
    e2 = store.tracks.upsert_track('vid2', 'Track', 'Artist', 'Album', 200)
    mbid = '11111111-1111-1111-1111-111111111111'
    store.tracks.metadata_choices.select(e1, 'mb_recording_id', mbid, 'musicbrainz', now=10)
    store.tracks.metadata_choices.select(e2, 'mb_recording_id', mbid, 'musicbrainz', now=11)
    assert len(store.tracks.repository.duplicate_mbid_candidates()) == 2
    matcher = store.tracks.recording_matcher()
    choice = matcher.catalog({'title': 'Track', 'artist': 'Artist', 'duration_s': 200})
    assert choice['status'] == 'matched'
    assert catalog_work_grooming._run_mbid_dedupe_one(store, 20)
    assert store.tracks.repository.duplicate_mbid_candidates() == []
    assert store.tracks.repository.entry_for_source('vid1', None)['recording_id'] == store.tracks.repository.entry_for_source('vid2', None)['recording_id']


def test_2379_dj_mix_variants_and_trackdone_duration():
    raw = json.dumps([
        {'ts': '2024-03-01T10:00:00Z', 'master_metadata_track_name': 'Strobe',
         'master_metadata_album_artist_name': 'deadmau5', 'spotify_track_uri': 'spotify:track:strobe',
         'ms_played': 240000, 'reason_end': 'trackdone'},
        {'ts': '2024-03-01T11:00:00Z', 'master_metadata_track_name': 'Strobe',
         'master_metadata_album_artist_name': 'deadmau5', 'spotify_track_uri': 'spotify:track:strobe',
         'ms_played': 90000, 'reason_end': 'fwdbtn'},
    ])
    eligible, _ = prepare_streaming_history(raw)
    assert all(row['duration_s'] == 240 for row in eligible)

    assert recording_matching.album_key('For Lack of a Better Name (Bonus Track Version)') == 'for lack of a better name'
    matcher = RecordingMatcher([{
        'recording_id': 1, 'identity_key': 'k1', 'title': 'Mirrors - Mixed',
        'artist': 'Bicep', 'album': 'Global Underground (DJ Mix)', 'duration_s': 240,
    }])
    res = matcher.catalog({'title': 'Mirrors', 'artist': 'Bicep', 'album': 'Global Underground', 'duration_s': 241})
    assert res['status'] == 'matched' and res['match']['recording_id'] == 1


def test_2382_spotify_history_unresolved_promotes_merges_and_reaps(store, monkeypatch):
    iid = store.accounts.upsert_account('main', None, True)
    raw = json.dumps([
        {'ts': '2024-01-01T10:00:00Z', 'master_metadata_track_name': 'Promote Me',
         'master_metadata_album_artist_name': 'Indie Band', 'master_metadata_album_album_name': 'First LP',
         'spotify_track_uri': 'spotify:track:prom', 'ms_played': 200000, 'reason_end': 'trackdone'},
        {'ts': '2024-01-02T10:00:00Z', 'master_metadata_track_name': 'Merge Me',
         'master_metadata_album_artist_name': 'Indie Band',
         'spotify_track_uri': 'spotify:track:merg', 'ms_played': 180000, 'reason_end': 'trackdone'},
        {'ts': '2024-01-03T10:00:00Z', 'master_metadata_track_name': 'Absent Track',
         'master_metadata_album_artist_name': 'Indie Band',
         'spotify_track_uri': 'spotify:track:abs', 'ms_played': 190000},
    ])
    report = import_spotify_data(store, raw)
    assert report['matched'] == 3 and report['unmatched'] == 0 and report['pending_youtube'] == 3
    prom_entry = store.tracks.repository.entry_for_source(None, 'spotify:track:prom')
    assert prom_entry['source_type'] == 'unresolved'
    # Included in #1363 shared Library scope while remaining non-playable until resolved.
    lib_ids = {r[0] for r in store.conn.execute(f'SELECT recording_id FROM ({recording_library.TRACKS_SQL})')}
    assert prom_entry['recording_id'] in lib_ids
    assert store.conn.execute(f'SELECT COUNT(*) FROM ({catalog_query.LIBRARY_RECORDINGS_SQL})').fetchone()[0] == 3

    # Add Merge Me via YouTube sync BEFORE resolution, then resolve Promote Me via YouTube Music search.
    store.tracks.upsert_track('yt-merg', 'Merge Me', 'Indie Band', None, 180)
    monkeypatch.setattr(spotify, 'track_metadata', lambda uri: None)

    prom_yt = _track('yt-prom', 'Promote Me', 'Indie Band', dur=200, album='First LP')

    class ResClient(FakeClient):
        def search(self, query, filter='songs', **options):
            if 'Promote Me' in query:
                return [prom_yt]
            return []

    monkeypatch.setattr('yt_playlist.rec.spotify_source_resolution.account_access', lambda c: c)
    assert spotify_source_resolution.run_one(store, 5000.0, {iid: ResClient()})

    # Promote Me promoted in-place with original recording_id and play preserved.
    promoted = store.tracks.repository.entry_for_source('yt-prom', None)
    assert promoted['id'] == prom_entry['id'] and promoted['source_type'] == 'youtube'
    # Merge Me merged into yt-merg without duplicating plays.
    assert store.tracks.repository.entry_for_source(None, 'spotify:track:merg') is None
    assert len([r for r in store.history.play_events_since(0) if r['identity_key'] == store.tracks.identity_key_for_video('yt-merg')]) == 1
    # Removing spotify_export history reaps orphaned Spotify-only unresolved stubs (Absent Track), keeping YouTube tracks.
    store.history.remove_listening_source('spotify_export', iid)
    assert store.tracks.repository.entry_for_source(None, 'spotify:track:abs') is None
    assert store.tracks.repository.entry_for_source('yt-prom', None) is not None


def test_2353_2377_async_spotify_history_and_home_notice_and_dismiss(store, monkeypatch, home_page_bytecode):
    store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('yt1', 'Song', 'Artist', None, 180)
    raw = json.dumps([{'ts': '2024-01-01T10:00:00Z', 'master_metadata_track_name': 'Song',
                       'master_metadata_album_artist_name': 'Artist', 'spotify_track_uri': 'spotify:track:1',
                       'ms_played': 180000}])
    with _web_client(store, {}, monkeypatch, home_page_bytecode) as (client, _app):
        res = client.post('/import/spotify', files={'file': ('Streaming_History_Audio_0.json', raw.encode(), 'application/json')})
        assert res.status_code == 200
        assert res.headers.get('HX-Retarget') == '#spotify-import-block'
        deadline = time.monotonic() + 5
        final = res
        while time.monotonic() < deadline:
            if 'Spotify import complete' in final.text:
                break
            final = client.get('/import/spotify/status')
            time.sleep(0.01)
        assert 'Spotify import complete' in final.text

        home_notices = client.get('/?panel=notices')
        assert home_notices.status_code == 200
        assert 'id="spotify-history-notice"' in home_notices.text
        assert 'Spotify history import complete.' in home_notices.text
        assert '1 track-day and 1 play added.' in home_notices.text
        for days, plays, expected in (
            (1, 2, '1 track-day and 2 plays added.'),
            (2, 1, '2 track-days and 1 play added.'),
            (0, 0, '0 track-days and 0 plays added.'),
        ):
            store.settings.set_document('spotify_import_report', {
                'status': 'done', 'plays_added': days, 'events_added': plays})
            assert expected in client.get('/import/spotify/notice').text
        assert client.post('/import/spotify/dismiss').status_code == 200
        assert 'id="spotify-history-notice"' not in client.get('/?panel=notices').text


def test_2382_reconcile_spotify_pages_past_first_200_unresolved_stubs(store):
    store.accounts.upsert_account('main', None, True)
    payload = [
        {
            'ts': f'2024-01-{(idx % 28) + 1:02d}T10:{idx % 24:02d}:00Z',
            'master_metadata_track_name': f'Tail Song {idx}',
            'master_metadata_album_artist_name': 'Tail Artist',
            'spotify_track_uri': f'spotify:track:tail_{idx}',
            'ms_played': 200000,
            'reason_end': 'trackdone',
        }
        for idx in range(205)
    ]
    report = import_spotify_data(store, json.dumps(payload))
    assert report['matched'] == 205 and report['unmatched'] == 0

    # Later catalog observation arrives for the 205th unresolved stub (past the first 200).
    store.tracks.upsert_track('yt-tail-204', 'Tail Song 204', 'Tail Artist', None, 200)
    target_key = store.tracks.identity_key_for_video('yt-tail-204')

    merged = store.history.reconcile_spotify(lambda: store.tracks.recording_matcher())
    assert merged >= 1
    assert store.tracks.repository.entry_for_source(None, 'spotify:track:tail_204') is None
    assert store.conn.execute(
        'SELECT COUNT(*) FROM recordings WHERE redirect_recording_id IS NULL'
    ).fetchone()[0] == 205
    assert any(
        ev['identity_key'] == target_key
        for ev in store.history.play_events_since(0)
    )
    # Re-running with no catalog changes hits the settled memoized signature without merging again.
    assert store.history.reconcile_spotify(lambda: store.tracks.recording_matcher()) == 0


def test_2379_extended_mix_requires_same_album_and_keeps_untagged_local_separate():
    same_album_matcher = RecordingMatcher([{
        'recording_id': 1, 'identity_key': 'k1', 'title': 'Harmonia (Extended Mix)',
        'artist': 'Orkidea', 'album': 'In Search of Sunrise 15', 'duration_s': 420,
    }])
    assert same_album_matcher.catalog({
        'title': 'Harmonia', 'artist': 'Orkidea', 'album': 'In Search of Sunrise 15 (Deluxe)', 'duration_s': 420,
    })['status'] == 'matched'
    assert same_album_matcher.catalog({
        'title': 'Harmonia', 'artist': 'Orkidea', 'album': '', 'duration_s': 420,
    })['status'] == 'unmatched'
    assert same_album_matcher.catalog({
        'title': 'Harmonia', 'artist': 'Orkidea', 'album': 'Different Compilation', 'duration_s': 420,
    })['status'] == 'unmatched'
