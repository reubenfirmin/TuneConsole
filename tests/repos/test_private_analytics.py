"""Reporting reads release the serving connection; worker snapshots track inputs."""
from concurrent.futures import ThreadPoolExecutor
from yt_playlist.core import sqlite as sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from tests.home_fixture_support import home_page_bytecode, without_metadata_providers
from tests.store_fixture_support import (
    _file_consumer_store, bounded_consumer_schema, native_sql_calls, without_query_timing,
)
from yt_playlist.util.matching import identity_key
from yt_playlist.web.app import create_app
from yt_playlist.web.routes import charts as chart_routes
from yt_playlist.controllers.analytics_queries import AnalyticsQueries
from yt_playlist.composition import analytics_composition


pytestmark = pytest.mark.usefixtures('without_query_timing')


@pytest.fixture(scope='session')
def _pristine_current_schema(_pristine_empty_schema):
    return _pristine_empty_schema


@pytest.fixture
def file_backed_store(tmp_path, _pristine_current_schema):
    # Preserve fresh actual reporting connections, locks and revision guards.
    # No reader reuse here: the concurrency tests own allocation and closure.
    with _file_consumer_store(tmp_path, _pristine_current_schema) as database:
        yield database


@pytest.fixture
def chart_http(monkeypatch, without_metadata_providers, home_page_bytecode):
    from fastapi import APIRouter
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, audio_vibes, charts

    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [module.build(ctx)
        for module in (app_update, audio_vibes, charts)])
    monkeypatch.setattr(webapp, 'build_bridge_route', lambda ctx: APIRouter())
    monkeypatch.setattr(webapp, '_install_idle_shutdown', lambda *args: None)
    templates = webapp.Jinja2Templates

    def compiled_templates(*args, **kwargs):
        result = templates(*args, **kwargs)
        result.env.bytecode_cache = home_page_bytecode
        return result

    # The two consistency owners still render their actual pages and use
    # fresh reporting connections around each genuine between-query commit.
    monkeypatch.setattr(webapp, 'Jinja2Templates', compiled_templates)


@pytest.fixture
def library(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('main', None, True)
    entry = store.tracks.upsert_track('video', 'Song', 'Artist', 'Album', 180,
                                     album_browse_id='B', thumbnail='/cover.png')
    playlist = store.playlists.upsert_playlist(account, 'PL', 'Mix', 1, 'h', 0)
    store.playlists.set_playlist_tracks(playlist, [entry])
    store.collection.add_saved_album({'browse': 'B', 'title': 'Album', 'artist': 'Artist'})
    store.history.record_play_event(account, identity_key('Song', 'Artist'), 'video', 100)
    return store, account, playlist


OPERATIONS = [
    ('charts', 'ticker_thumbnails', ('artist',)),
    ('charts', 'history_bounds', ()),
    ('charts', 'corpus_distribution', ('artist',)),
    ('charts', 'listen_distribution', ('artist',)),
    ('charts', 'get_playlist_listen_stats', ()),
    ('charts', 'top_tracks', ()),
    ('charts', 'playlist_tracks_detail', ('playlist',)),
    ('charts', 'album_tracks_detail', ('B',)),
    ('charts', 'artist_songs', ('Artist',)),
    ('charts', 'story_tracks', ()),
    ('collection', 'taste_album_contexts', ()),
    ('collection', 'saved_albums_recency', ()),
    ('collection', 'collection_albums', ()),
    ('collection', 'collection_artists', ()),
    ('collection', 'artist_albums', ('Artist',)),
    ('rec_evidence', 'generated_only_keys_between', (0, 200000)),
    ('trends', 'ledger_day_counts', ()),
    ('trends', 'ledger_track_plays', (0, 200)),
    ('trends', 'ledger_artist_plays', (0, 200)),
    ('trends', 'play_hours', (0, 200)),
]


@pytest.mark.parametrize('repo_name,method,args', OPERATIONS,
                         ids=[f'{repo}.{method}' for repo, method, _ in OPERATIONS])
def test_slow_analytics_do_not_block_foreground_writes(library, monkeypatch, repo_name, method, args):
    store, _, playlist = library
    entered, release = threading.Event(), threading.Event()
    connections, timed_out = [], []
    original = store._make_reader

    def make_reader(**options):
        reader = original(**options)
        connections.append(reader.conn)

        def trace(sql):
            if (not entered.is_set() and sql.lstrip().upper().startswith(('SELECT', 'WITH'))
                    and 'sqlite_schema' not in sql):
                entered.set()
                if not release.wait(5):
                    timed_out.append(sql)

        reader.conn.set_trace_callback(trace)
        return reader

    store._close_reader_pool(permanent=False)
    monkeypatch.setattr(store, '_make_reader', make_reader)
    values = tuple(playlist if value == 'playlist' else value for value in args)
    kwargs = {'since': 0, 'artist': 'Artist'} if method == 'story_tracks' else {}
    with ThreadPoolExecutor(2) as workers:
        pending = workers.submit(getattr(getattr(store, repo_name), method), *values, **kwargs)
        try:
            assert entered.wait(5), 'Analytics never used a private reader'
            workers.submit(store.settings.set_setting, 'foreground', 'saved').result(2)
        finally:
            release.set()
        assert isinstance(pending.result(5), (dict, list, tuple, set))
    assert not timed_out
    # Presentation may read once more after the query; pooled readers return idle
    # and close when the reader pool drains.
    assert 1 <= len(connections) <= 2
    for connection in connections:
        assert not connection.in_transaction
    store._close_reader_pool(permanent=False)
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError, match='closed'):
            connection.execute('SELECT 1')
    assert store.settings.get_setting('foreground') == 'saved'


def test_playlist_analytics_in_owned_transaction_see_uncommitted_membership(library, monkeypatch):
    store, _, playlist = library
    assert len(store.charts.playlist_tracks_detail(playlist)) == 1

    def forbidden():
        pytest.fail('Owned transaction opened a separate committed-data reader')

    monkeypatch.setattr(store, '_make_reader', forbidden)
    with store._lock:
        store.conn.execute('DELETE FROM playlist_items WHERE playlist_id=?', (playlist,))
        try:
            assert store.charts.playlist_tracks_detail(playlist) == []
        finally:
            store.conn.rollback()


def test_album_context_memo_keeps_history_dependencies(library):
    store, account, _ = library
    key = identity_key('Song', 'Artist')
    # Warm the real guarded-reader memo, then hit it in another snapshot.
    with store.read_snapshot() as first:
        assert first.store.collection.taste_album_contexts()
    with store.read_snapshot() as second:
        assert second.store.collection.taste_album_contexts()
        store.history.record_play_event(account, key, 'video', 2 * 86400)
        assert not second.publish(lambda: pytest.fail('Memoized album context lost its evidence dependency'),
                                  validate_inputs=True)


@pytest.mark.usefixtures('native_sql_calls')
def test_chart_sections_allow_commits_between_queries(library, monkeypatch, chart_http):
    store, account, _ = library
    original, changed = AnalyticsQueries.ticker, []

    def ticker(reader, dimension, periods, playlist_sessions=None):
        result = original(reader, dimension, periods, playlist_sessions)
        if not changed:
            changed.append(True)

            def commit():
                store.tracks.upsert_track('late', 'Later', 'Later artist', None, 180)
                store.history.record_history_plays(account, 86400,
                    [identity_key('Later', 'Later artist')], source_timezone='UTC')

            # The request thread holds the read role; another writer commits.
            with ThreadPoolExecutor(1) as writer:
                writer.submit(commit).result(5)
        return result

    monkeypatch.setattr(AnalyticsQueries, 'ticker', staticmethod(ticker))
    app = create_app(store, lambda: {}, now_fn=lambda: 3 * 86400, background_work=False)
    client = TestClient(app, base_url='http://127.0.0.1')
    first = client.get('/charts?view=genres')
    assert first.status_code == 200
    assert changed and 'songs' not in first.context
    artists = client.get('/charts/panel?view=artists')
    assert 'Later artist' in {row['label'] for row in artists.context['chart']['rows']}
    following = client.get('/charts/panel?view=songs')
    assert following.status_code == 200
    assert {song['title'] for song in following.context['songs']} == {'Song', 'Later'}


@pytest.mark.usefixtures('native_sql_calls')
def test_artist_report_reads_current_saved_flags_after_song_query(library, monkeypatch, chart_http):
    from yt_playlist.repos.charts import ChartsRepo
    store, _, _ = library
    original, changed = ChartsRepo.artist_songs, []

    def songs(reader, *args, **kwargs):
        result = original(reader, *args, **kwargs)
        if not changed:
            changed.append(True)
            with ThreadPoolExecutor(1) as writer:
                writer.submit(store.collection.remove_saved_album, 'B').result(5)
        return result

    monkeypatch.setattr(ChartsRepo, 'artist_songs', songs)
    monkeypatch.setattr(analytics_composition, 'fetch_artist_info', lambda *args: None)
    app = create_app(store, lambda: {}, now_fn=lambda: 3 * 86400, background_work=False)
    client = TestClient(app, base_url='http://127.0.0.1')
    first = client.get('/artist?name=Artist')
    assert first.status_code == 200
    assert not first.context['collection'][0]['saved']
    assert 'B' not in first.context['saved_owners']
    following = client.get('/artist?name=Artist')
    assert following.status_code == 200
    assert not following.context['collection'][0]['saved']
    assert 'B' not in following.context['saved_owners']
