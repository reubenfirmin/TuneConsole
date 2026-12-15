"""Album Enrich changes only songs present in the ordinary album table."""
import json
import re
from yt_playlist.core import sqlite as sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient, only_provider
from tests.home_fixture_support import without_metadata_providers
from tests.test_local_source_storage import snapshot
from yt_playlist.library.album_catalog import remember_album
from yt_playlist.providers import musicbrainz
from yt_playlist.providers.base import EnrichmentResult
from yt_playlist.repos import album_tracklists
from yt_playlist.web.app import create_app


@pytest.mark.usefixtures('without_metadata_providers', 'canonical_genre_matcher')
@pytest.mark.parametrize('kind', ['published', 'replaced', 'repeated', 'unresolved',
                                  'empty-selection', 'incidental', 'local'])
def test_album_enrich_matches_displayed_songs_and_retains_excluded_metadata(
        file_backed_store, tmp_path, monkeypatch, kind):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    outside = store.tracks.upsert_track('outside', 'Outside Song', 'Artist', 'Album', 180)
    if kind == 'local':
        store.tracks.publish_local_music(snapshot(tmp_path), 10)
        row = store.conn.execute("SELECT album_id,provider_id FROM album_provider_ids "
                                 "WHERE provider='local'").fetchone()
        album_id, browse = row['album_id'], row['provider_id']
        album = None
        expected_titles = ['Song 0', 'Song 1']
    else:
        browse = 'scope-album'
        store.tracks.upsert_track('first', 'First Song', 'Artist', 'Album', 180, album_browse_id=browse)
        store.tracks.upsert_track('second', 'Second Song', 'Artist', 'Album', 180, album_browse_id=browse)
        album_id = store.collection.album_id(browse)
        tracks = [{'videoId': 'second', 'title': 'Second Song', 'duration': '3:00'},
                  {'videoId': 'first', 'title': 'First Song', 'duration': '3:00'}]
        album = {'title': 'Album', 'artists': [{'name': 'Artist'}], 'tracks': tracks}
        expected_titles = ['Second Song', 'First Song']
        if kind == 'replaced':
            remember_album(store, browse, {**album, 'tracks': [
                {'videoId': 'outside', 'title': 'Outside Song', 'duration': '3:00'}]})
        if kind == 'repeated':
            album = {**album, 'tracks': [*tracks, tracks[0]]}
        if kind in ('unresolved', 'empty-selection'):
            album = {**album, 'tracks': ([*tracks, {'videoId': 'unavailable'}]
                                       if kind == 'unresolved' else [{'videoId': 'unavailable'}])}
            if kind == 'empty-selection':
                expected_titles = []
        if kind != 'incidental':
            remember_album(store, browse, album)
        else:
            expected_titles = ['First Song', 'Second Song', 'Outside Song']
        store.collection.replace_saved_albums([{'browse': browse, 'title': 'Album', 'artist': 'Artist'}])
    album_tracklists.associate(store.conn, album_id, outside, 'youtube')
    store.conn.commit()
    only_provider(store, 'musicbrainz')
    calls = []

    def probe(track, _store):
        calls.append(track['title'])
        return EnrichmentResult('musicbrainz', {'year': '1997'}, genre_tags=('rock',))

    monkeypatch.setattr(musicbrainz, 'probe', probe)
    app = create_app(store, lambda: {account: FakeClient(
        albums={browse: album} if album and kind != 'incidental' else {})},
                     background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        page = client.get('/album', params={'browse': browse})
        assert page.status_code == 200
        shown_titles = re.findall(r'<tr class="srow[^"]*"[^>]* data-title="([^"]*)"', page.text)
        shown_titles = list(dict.fromkeys(title for title in shown_titles if title != 'unavailable track'))
        if kind == 'incidental':
            titles = {title.lower(): title for title in expected_titles}
            assert set(shown_titles) == set(titles)
            expected_titles = [titles[title] for title in shown_titles]
        else:
            assert shown_titles == [title.lower() for title in expected_titles]
        selected = list(dict.fromkeys(t['track_id'] for t in store.charts.album_tracks_detail(browse)
                                      if t['track_id'] is not None))
        for entry in [*selected, outside]:
            store.enrichment.upsert_conflict(entry, 'year', [
                {'provider': 'musicbrainz', 'value': '1997'}, {'provider': 'lastfm', 'value': '2001'}])
        page = client.get('/album', params={'browse': browse})
        assert f"'/album/{browse}', {len(selected)})" in page.text
        conflicts = client.get(f'/album/{browse}/conflicts')
        assert conflicts.status_code == 200
        assert ('Outside Song' in conflicts.text) == (kind == 'incidental')
        response = client.post(f'/album/{browse}/enrich')
        assert response.status_code == 200
        assert app.state.ctx.work.wait(10)
        job = app.state.ctx.jobs.get(response.json()['job_id'])
        assert job.done and not job.error, job.error
        assert calls == expected_titles
        stream = client.get(f'/playlist/enrich/events/{job.id}')
        assert stream.status_code == 200
        events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith('data: ')]
        assert events[-1] == {'type': 'end', 'error': False}
        assert len([event for event in events if event['type'] == 'track']) == len(expected_titles)
    with closing(sqlite3.connect(store._db_path)) as reopened:
        for entry in set(selected) | {outside}:
            row = reopened.execute('SELECT genre,mb_year FROM catalog_tracks WHERE id=?', (entry,)).fetchone()
            assert row == (('Rock', '1997') if entry in selected else (None, None))
