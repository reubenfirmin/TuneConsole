"""The personal portrait uses observed behavior without training exclusions or guessed time."""
from datetime import datetime, timezone
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from tests.conftest import seed_catalog_track
from tests.rec.test_summary_maintenance import worker_for, tick
from yt_playlist.core.activity import WorkBudgetExceeded
from yt_playlist.library import live_plays, ratings
from yt_playlist.rec import listening_analytics as analytics, maintenance
from yt_playlist.composition.playback_feedback import drain
from yt_playlist.repos.listening_analytics import ListeningAnalyticsRepo
from yt_playlist.rec.listening_policy import PLAYER_KINDS
from yt_playlist.controllers import analytics_preparation
from yt_playlist.web.app import create_app

NOW = datetime(2026, 10, 24, 12, tzinfo=timezone.utc).timestamp()


@pytest.fixture(autouse=True)
def listening_enabled(monkeypatch, store):
    monkeypatch.setenv('YT_PLAYLIST_LISTENING_CHARTS', '1')
    store.settings.set_setting('listening_timezone', 'UTC')


def seed(store):
    iid = store.accounts.upsert_account('Listener', None, True)
    for key, artist, genre in [('a', 'A', 'Techno'), ('b', 'A', 'Techno'), ('c', 'B', 'Jazz')]:
        seed_catalog_track(store, key, key.upper(), artist, video_id='v'+key, genre=genre)
    return iid


def total(payload, field):
    return sum(row[payload['columns'].index(field)] for row in payload['rows'])


def event(store, iid, kind, at, position=None, *, playlist='LM', payload=None, video='va'):
    store.player_events.record_player_event(iid, kind, video, position, 1000, playlist,
                                           json.dumps(payload or {}), at)


def test_empty_generation_and_serving_never_calculate(store, monkeypatch):
    app = create_app(store, lambda: {}, now_fn=lambda: NOW)
    with TestClient(app) as client:
        assert client.get('/charts/listening-data').status_code == 202
        payload = analytics.build(store, NOW)
        assert payload['rows'] == []
        encoded = store.listening_analytics.encoded()
        monkeypatch.setattr(analytics_preparation, 'calculate', lambda *a: pytest.fail('calculated on request'))
        response = client.get('/charts/listening-data')
        assert response.status_code == 200 and response.text == encoded
        assert response.headers['cache-control'] == 'no-store'


def test_generated_plays_coarse_evidence_and_discovery_use_complete_history(store):
    iid = seed(store)
    store.playlists.upsert_playlist(iid, 'mix', 'Mix', 1, '', 1)
    store.playlists.mark_generated_playlist('mix')
    store.history.record_history_plays(iid, NOW-86400*10, ['a'], source_timezone='UTC')
    store.history.record_play_event(iid, 'a', 'va', NOW-86400, playlist_ytm_id='mix')
    store.history.record_play_event(iid, 'b', 'vb', NOW-86000, playlist_ytm_id='OLAK5uy_album')
    store.history.record_play_event(iid, 'c', 'vc', NOW-85000, playlist_ytm_id='LM')
    payload = analytics.build(store, NOW)
    assert total(payload, 'plays') == 3
    assert total(payload, 'sightings') == 1  # live calendar observations do not double-count plays
    assert total(payload, 'new_tracks') == 2
    assert total(payload, 'new_artists') == 1
    assert total(payload, 'rated') == 0  # mutable play-event status is not historical evidence
    by_format = {row[3]: row for row in payload['rows'] if row[4]}
    assert set(by_format) == {'mixes', 'albums', 'liked'}
    generated, = (row for row in store.history.listening_window_plays(NOW - 86400, NOW)
                  if row['identity_key'] == 'a')
    assert generated['generated']


def test_initial_capture_without_discovery_sources_does_not_become_discovery(store):
    iid = seed(store)
    # A large first sync is still the start of a record, even with an old sighting.
    for index in range(30):
        key = f'baseline-{index}'
        seed_catalog_track(store, key, key, f'Artist {index}', video_id=f'v-{index}')
    store.history.record_history_plays(iid, NOW-60*86400, ['baseline-0'], source_timezone='UTC')
    for index in range(100):
        store.history.record_play_event(iid, f'baseline-{index%30}', f'v-{index%30}', NOW-40*86400+index)
    for ago in range(39, 26, -1):
        store.history.record_history_plays(iid, NOW-ago*86400, ['baseline-0'], source_timezone='UTC')
    store.history.record_play_event(iid, 'a', 'va', NOW-86400)
    payload = analytics.build(store, NOW)
    assert total(payload, 'discovery_tracks') == 0
    assert total(payload, 'discovery_artists') == 0
    assert payload['discovery_start'] is None
    assert payload['first_seen']['baseline-0'] == '2026-08-25'
    assert not any('cohort' in row for row in payload['catalog'].values())


@pytest.mark.parametrize('days', [10, 40])
@pytest.mark.parametrize('zone,expected_day', [('UTC', '14'), ('America/Costa_Rica', '13')])
def test_discovery_calendar_starts_at_generation_before_any_listen(store, days, zone, expected_day):
    iid = seed(store)
    store.settings.set_setting('listening_timezone', zone)
    a, b, c = [store.conn.execute('SELECT id FROM recordings WHERE identity_key=?', (key,)).fetchone()[0]
               for key in ('a', 'b', 'c')]
    first = NOW-days*86400-9*3600  # 03:00 UTC, still the previous date in Costa Rica.
    store.discovery.repository.retain_track_source(a, 'va', first, store.discovery._origin('discovery'))
    store.discovery.repository.retain_track_source(a, 'va', first+3600, store.discovery._origin('spotify_model'))
    # Imported provenance and imported listening can predate app discovery by years.
    imported = store.history.repository.record_takeout_import('calendar-import', iid, NOW, None, None, 0)
    for origin in (store.discovery._origin(f'spotify_export:{iid}'), store.discovery._takeout_origin(imported)):
        store.discovery.repository.retain_track_source(b, 'vb', NOW-5000*86400, origin)
    store.history.record_history_plays(iid, NOW-5000*86400, ['b'], source_timezone='UTC')
    store.discovery.repository.retain_track_source(c, 'vc', NOW+86400, store.discovery._origin('discovery'))
    payload = analytics.build(store, NOW)
    # Two installations with different source dates have different calendars.
    month = '10' if days == 10 else '09'
    assert payload['discovery_start'] == f'2026-{month}-{expected_day}'
    assert total(payload, 'discovery_tracks') == 0  # First generated does not mean first heard.
    assert store.listening_analytics.prepared()['discovery_start'] == payload['discovery_start']
    store.history.record_play_event(iid, 'a', 'va', NOW-100)
    assert analytics.build(store, NOW)['discovery_start'] == payload['discovery_start']


@pytest.mark.parametrize('days', [0, 40])
def test_local_pool_run_starts_calendar_after_ten_year_spotify_import(store, monkeypatch, days):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from tests.conftest import FakeClient
    from yt_playlist.composition import discovery_composition
    from yt_playlist.rec.rec_worker import RecWorker
    from yt_playlist.web.context import Ctx

    iid = seed(store)
    old = datetime(2016, 10, 24, 12, tzinfo=timezone.utc).timestamp()
    store.history.import_spotify_listens(iid, [('spotify:track:a', old, 'A', 'a')])
    before = analytics.build(store, NOW)
    assert before['discovery_start'] is None
    assert min(row[0] for row in before['rows']) == '2016-10-24'

    started = NOW - days * 86400
    ctx = Ctx(store=store, client_provider=lambda: {iid: FakeClient()}, now_fn=lambda: started,
              templates=None, jobs=None)
    monkeypatch.setattr(discovery_composition, 'artists', lambda _: SimpleNamespace(query=Mock(return_value=[])))
    worker = RecWorker(ctx)
    monkeypatch.setattr(worker, '_start_loop', lambda: None)
    try:
        # A scheduled poll held for explicit pause has not run a pool. Releasing
        # that hold must still allow the first empty pass to establish day 0.
        store.activity_paused = True
        assert worker.work.worker('discovery', worker._discover, started, skip_empty=True)() is None
        assert analytics.build(store, NOW)['discovery_start'] is None
        store.activity_paused = False
        # Exercise the ordinary worker and its shared execution ledger. A real
        # pool pass with no candidates still establishes this installation's day 0.
        result = worker.work.worker('discovery', worker._discover, started, skip_empty=True)()
        assert result is not None
        assert not store.discovery.discovered_track_keys()
    finally:
        worker.shutdown()
    payload = analytics.build(store, NOW)
    expected = '2026-10-24' if days == 0 else '2026-09-14'
    assert payload['discovery_start'] == expected
    assert store.listening_analytics.prepared()['discovery_start'] == expected
    assert min(row[0] for row in payload['rows']) == '2016-10-24'
    assert total(payload, 'discovery_tracks') == 0

    # Importing still older history afterwards cannot move Discovery backwards.
    store.history.import_spotify_listens(iid, [('spotify:track:b', old-366*86400, 'A', 'b')])
    assert analytics.build(store, NOW)['discovery_start'] == expected


def test_failed_unrelated_and_future_worker_runs_do_not_start_discovery(store):
    from yt_playlist.core.paths import logs_dir
    from yt_playlist.core.worker_ledger import WorkerLedger

    seed(store)
    ledger = WorkerLedger(logs_dir() / 'worker-executions')
    for job, status, at in [('enrichment', 'completed', NOW-86400),
                            ('discovery', 'failed', NOW-86400),
                            ('discovery', 'cancelled', NOW-86400),
                            ('discovery', 'deferred', NOW-86400),
                            ('discovery', 'completed', NOW+86400)]:
        ledger.append(dict(job=job, status=status, started_at=at, finished_at=at+1, duration=1))
    ledger.append(dict(job='discovery', status='completed', started_at=NOW-1,
                       finished_at=NOW-2, duration=1))
    assert analytics.build(store, NOW)['discovery_start'] is None


def test_discovery_charts_require_sourcing_before_first_listen_and_retain_graduates(store):
    iid = seed(store)
    recording = store.conn.execute("SELECT id FROM recordings WHERE identity_key='a'").fetchone()[0]
    source = store.discovery._origin('discovery')
    store.discovery.repository.retain_track_source(recording, 'va', NOW-10*86400, source)
    store.discovery.repository.retain_track_source(recording, 'va', NOW-9*86400, source)
    # The same song has another discovery origin and is now in the Library.
    store.discovery.repository.retain_track_source(recording, 'va', NOW-8*86400,
                                                   store.discovery._origin('spotify_model'))
    assert not store.conn.execute('SELECT is_discovery FROM recordings WHERE id=?', (recording,)).fetchone()[0]
    for offset in (-2*86400, -2*86400+3600, -86400, -86400+3600, 0):
        store.history.record_play_event(iid, 'a', 'va', NOW+offset)
    # A Library song with no Discovery provenance is not an introduction.
    store.history.record_play_event(iid, 'b', 'vb', NOW-300)
    # Imported dated listening establishes prior familiarity even when an exact
    # play later follows an app discovery.
    recording_c = store.conn.execute("SELECT id FROM recordings WHERE identity_key='c'").fetchone()[0]
    store.discovery.repository.retain_track_source(recording_c, 'vc', NOW-86400, source)
    store.history.record_history_plays(iid, NOW-3*86400, ['c'], source_timezone='UTC')
    store.history.record_play_event(iid, 'c', 'vc', NOW-100)
    payload = analytics.build(store, NOW)
    assert total(payload, 'discovery_tracks') == 1
    assert total(payload, 'discovery_artists') == 1
    assert payload['catalog']['a']['cohort'] == {'first': '2026-10-22', 'age': 2,
                                               'repeats': [[0, 1], [1, 2], [2, 1]]}
    assert all('cohort' not in payload['catalog'][key] for key in ('b', 'c'))
    chunks, _ = analytics.partition(payload)
    cohorts = {key: row['cohort'] for chunk in chunks.values()
               for key, row in json.loads(chunk)['catalog'].items()}
    assert cohorts == {'a': payload['catalog']['a']['cohort']}


def test_later_discovery_and_import_provenance_do_not_claim_prior_listening(store):
    iid = seed(store)
    a = store.conn.execute("SELECT id FROM recordings WHERE identity_key='a'").fetchone()[0]
    b = store.conn.execute("SELECT id FROM recordings WHERE identity_key='b'").fetchone()[0]
    store.discovery.repository.retain_track_source(a, 'va', NOW-100, store.discovery._origin('discovery'))
    store.discovery.repository.retain_track_source(b, 'vb', NOW-1000,
        store.discovery._origin(f'spotify_export:{iid}'))
    store.history.record_play_event(iid, 'a', 'va', NOW-500)
    store.history.record_play_event(iid, 'a', 'va', NOW-50)
    store.history.record_play_event(iid, 'b', 'vb', NOW-400)
    # A new song from an already heard artist does not introduce that artist.
    d = seed_catalog_track(store, 'd', 'D', 'A', video_id='vd')
    store.discovery.repository.retain_track_source(d, 'vd', NOW-1000, store.discovery._origin('discovery'))
    store.history.record_play_event(iid, 'd', 'vd', NOW-300)
    payload = analytics.build(store, NOW)
    assert total(payload, 'new_tracks') == 3
    assert total(payload, 'discovery_tracks') == 1
    assert total(payload, 'discovery_artists') == 0
    assert {key for key, value in payload['catalog'].items() if 'cohort' in value} == {'d'}


def test_discovery_provenance_changes_invalidate_prepared_analytics(store):
    seed(store)
    before = maintenance.inputs(store, 'analytics', NOW)
    recording = store.conn.execute("SELECT id FROM recordings WHERE identity_key='a'").fetchone()[0]
    store.discovery.repository.retain_track_source(recording, 'va', NOW-86400, store.discovery._origin('discovery'))
    assert maintenance.inputs(store, 'analytics', NOW) != before


def test_midnight_sample_is_split_and_radio_context_is_durable(store):
    iid = seed(store)
    from yt_playlist.repos import radio_provenance
    with store.conn:
        radio_provenance.remember(store.conn, 'saved-radio', iid)
    midnight = NOW - 12*3600
    event(store, iid, 'tick', midnight-10, 0, playlist='saved-radio')
    event(store, iid, 'tick', midnight+20, 30, playlist='saved-radio')
    payload = analytics.build(store, NOW)
    assert [(row[0],row[3],row[payload['columns'].index('seconds')]) for row in payload['rows']] == [
        ('2026-10-23', 'radio', 10), ('2026-10-24', 'radio', 20)]


def test_confirmed_action_history_survives_clear_and_native_or_sync_state_is_not_an_action(store):
    iid=seed(store)
    ratings.record_observations(store,iid,{'va':'LIKE'},source='sync',now=NOW-500)
    assert live_plays.handle_play_event(SimpleNamespace(store=store),
        {'videoId': 'vb', 'title': 'B', 'artist': 'A', 'likeStatus': 'LIKE'}, NOW-400)
    assert drain(store)
    ratings.record_confirmed(store,iid,'va','DISLIKE',NOW-300)
    ratings.record_confirmed(store,iid,'va','INDIFFERENT',NOW-200)
    ratings.record_confirmed(store,iid,'va','LIKE',NOW-100)
    ratings.record_confirmed(store,iid,'va','LIKE',NOW-90)
    payload=analytics.build(store,NOW)
    assert (total(payload,'hearts'),total(payload,'skulls'),total(payload,'clears'))==(1,1,0)
    with store.read_snapshot() as snapshot:
        actions = [row for batch in snapshot.store.listening_analytics.rating_actions(NOW) for row in batch]
    assert [(row['video_id'], row['previous_status'], row['status']) for row in actions] == [
        ('va', 'LIKE', 'DISLIKE'), ('va', 'DISLIKE', 'INDIFFERENT'), ('va', 'INDIFFERENT', 'LIKE')]


def test_publication_uses_compact_manifest_and_preserves_inflight_previous_chunks(store):
    iid=seed(store)
    store.discovery.repository.retain_track_source(store.conn.execute("SELECT id FROM recordings WHERE identity_key='a'").fetchone()[0],
        'va', NOW-200, store.discovery._origin('discovery'))
    store.history.record_play_event(iid,'a','va',NOW-100)
    payload=analytics.build(store,NOW)
    repo=store.listening_analytics
    manifest=repo.prepared()
    assert 'rows' not in manifest and 'catalog' not in manifest
    assert len(repo.encoded().encode())<32768
    first=manifest['chunks'][0]['key']
    chunk = json.loads(repo.encoded('listening_chunk:'+first))
    assert chunk['rows']==payload['rows']
    assert chunk['catalog']['a']=={'cohort':payload['catalog']['a']['cohort']}
    assert payload['catalog']['a']['title']  # Home still has its song metadata.
    store.history.record_play_event(iid,'b','vb',NOW-20)
    analytics.build(store,NOW)
    assert repo.encoded('listening_chunk:'+first)  # an already opened manifest still works
    current=repo.prepared()['chunks']
    assert all(c['bytes']<512*1024 for c in current)
    store.history.remove_listening_source('live', iid)
    analytics.build(store,NOW)
    assert not repo.prepared()['available']
    assert all(repo.encoded('listening_chunk:'+chunk['key']) for chunk in current)
    analytics.build(store,NOW)
    assert all(repo.encoded('listening_chunk:'+chunk['key']) is None
               for chunk in manifest['chunks']+current)


def test_rating_start_is_frozen_queued_and_never_borrowed_from_another_play(store):
    iid = store.accounts.upsert_account('Listener', None, True)
    ctx = SimpleNamespace(store=store)
    msg = dict(title='Song', artist='Artist', videoId='video', likeStatus='INDIFFERENT')
    assert live_plays.handle_play_event(ctx, msg, NOW-5000)
    assert not store.player_events.player_events_since(0, 'listen_start')  # request only queues
    assert drain(store)
    assert store.tracks.item_rating(iid, 'video') is None
    ratings.record_confirmed(store, iid, 'video', 'LIKE', NOW-4000)
    assert live_plays.handle_play_event(ctx, {**msg, 'likeStatus':'LIKE'}, NOW-3999)
    assert drain(store) == 1  # Projection deduplicates the play, preserving its first rating.
    assert live_plays.handle_play_event(ctx, msg, NOW-1000)
    assert drain(store)
    ratings.record_confirmed(store, iid, 'video', 'DISLIKE', NOW-100)
    payload = analytics.build(store, NOW)
    assert total(payload, 'plays') == 2
    assert total(payload, 'rated') == 2 and total(payload, 'liked') == 1
    assert total(payload, 'hearts') == 1 and total(payload, 'skulls') == 1


@pytest.mark.parametrize('status', ['', None])
def test_missing_start_rating_cannot_be_filled_by_a_later_readout(store, status):
    iid = store.accounts.upsert_account('Listener', None, True)
    ctx = SimpleNamespace(store=store)
    msg = dict(title='Song', artist='Artist', videoId='video', likeStatus=status)
    assert live_plays.handle_play_event(ctx, msg, NOW-5000)
    assert drain(store)
    assert live_plays.handle_play_event(ctx, {**msg, 'likeStatus': 'LIKE'}, NOW-4999)
    assert drain(store) == 1
    payload = analytics.build(store, NOW)
    assert total(payload, 'plays') == 1
    assert total(payload, 'rated') == total(payload, 'liked') == 0
    assert store.tracks.item_rating(iid, 'video')['status'] == 'LIKE'


def test_frozen_rating_survives_later_playlist_binding_without_crossing_other_starts(store):
    iid = seed(store)
    store.history.record_play_event(iid, 'a', 'va', NOW-1000)
    event(store, iid, 'listen_start', NOW-1000, playlist=None, payload={'rating': 'INDIFFERENT'})
    assert not store.history.record_play_event(iid, 'a', 'va', NOW-999, playlist_ytm_id='LM')
    play, = store.history.play_events_since(0)
    assert play['playlist_ytm_id'] == 'LM' and play['played_at'] == NOW-1000
    assert total(analytics.build(store, NOW), 'rated') == 1
    # A conflicting original playlist, another account, video or clock does not match.
    store.history.record_play_event(iid, 'b', 'vb', NOW-900, playlist_ytm_id='LM')
    event(store, iid, 'listen_start', NOW-900, playlist='other-playlist', video='vb', payload={'rating': 'LIKE'})
    other = store.accounts.upsert_account('Other', 'other', False)
    event(store, other, 'listen_start', NOW-900, playlist=None, video='vb', payload={'rating': 'LIKE'})
    event(store, iid, 'listen_start', NOW-899, playlist=None, video='vb', payload={'rating': 'LIKE'})
    payload = analytics.build(store, NOW)
    assert total(payload, 'rated') == 1 and total(payload, 'liked') == 0


def test_worker_schedules_telemetry_separately_and_throttles_it(store, monkeypatch):
    iid = seed(store)
    worker = worker_for(store, monkeypatch, [NOW])
    tick(worker)
    assert store.listening_analytics.encoded()
    assert not worker.projections.active
    event(store, iid, 'tick', NOW-30, 0)
    worker.projections.poll()
    assert not worker.jobs.has('analytics')  # at most one generation every two minutes
    worker.projections.retry.clear()
    worker.projections.poll()
    assert worker.jobs.has('analytics') and not worker.jobs.has('trends')
    assert not worker.jobs.visible
    original = analytics.build

    def build_without_model_spinner(*args):
        assert not worker.busy
        return original(*args)

    monkeypatch.setattr(analytics,'build',build_without_model_spinner)
    worker.work.coordinator.call(lambda: list(worker._run_pending()))
    assert worker.projections.retry['analytics'].failures == 0


def test_conflicting_sources_keep_last_good_and_scans_require_private_reader(store, monkeypatch):
    iid = seed(store)
    assert analytics.build(store, NOW)
    original = analytics_preparation.calculate

    def concurrent_tick(analytics_port, playlists, settings, player_events, now, **kwargs):
        assert analytics_port.repository.conn is not store.conn
        result = original(analytics_port, playlists, settings, player_events, now, **kwargs)
        event(store, iid, 'tick', NOW, 10)
        return result

    monkeypatch.setattr(analytics_preparation, 'calculate', concurrent_tick)
    assert analytics.build(store, NOW) is not None
    encoded = store.listening_analytics.encoded()

    def schema_change(analytics_port, playlists, settings, player_events, now, **kwargs):
        result = original(analytics_port, playlists, settings, player_events, now, **kwargs)
        with store.conn:
            store.conn.execute('CREATE TABLE analytics_schema_guard (value TEXT)')
        return result

    monkeypatch.setattr(analytics_preparation, 'calculate', schema_change)
    assert analytics.build(store, NOW) is None
    assert store.listening_analytics.encoded() == encoded
    with pytest.raises(RuntimeError, match='private worker snapshot'):
        list(ListeningAnalyticsRepo(store).catalog_rows())


def test_snapshot_scans_are_bounded_and_cancellable(store, monkeypatch):
    iid = seed(store)
    with store.conn:
        store.conn.executemany('INSERT INTO player_events(account_id,kind,video_id,position,at) VALUES (?,?,?,?,?)',
            [(iid, 'tick', 'va', n, NOW-1000+n) for n in range(600)])
    with store.read_snapshot() as snapshot:
        batches = list(ListeningAnalyticsRepo(snapshot.store).player(NOW, kinds=PLAYER_KINDS))
        assert [len(batch) for batch in batches] == [256,256,88]
        repo = ListeningAnalyticsRepo(snapshot.store)
        connection, lock = repo.conn, repo._lock
        state = {'locked': False, 'closed': False, 'fetches': 0}

        class Guard:
            def __enter__(self):
                lock.acquire()
                state['locked'] = True

            def __exit__(self, *args):
                state['locked'] = False
                lock.release()

        class CheckedCursor:
            def __init__(self, cursor):
                self.cursor = cursor

            def fetchmany(self, size):
                assert state['locked']
                state['fetches'] += 1
                return self.cursor.fetchmany(size)

            def close(self):
                assert state['locked']
                state['closed'] = True
                self.cursor.close()

        class CheckedConnection:
            def execute(self, *args):
                assert state['locked']
                return CheckedCursor(connection.execute(*args))

        with monkeypatch.context() as instrument:
            instrument.setattr(snapshot.store, '_lock', Guard())
            instrument.setattr(snapshot.store, 'conn', CheckedConnection())
            stream = repo.player(NOW, kinds=PLAYER_KINDS)
            assert len(next(stream)) == 256
            assert not state['locked']  # Consumer calculation must run outside the guard.

            def cancelled():
                raise WorkBudgetExceeded('cancelled between batches')

            instrument.setattr('yt_playlist.repos.listening_analytics.check_cancellable_work', cancelled)
            with pytest.raises(WorkBudgetExceeded, match='between batches'):
                next(stream)
        assert state == {'locked': False, 'closed': True, 'fetches': 1}
    assert ('player_events','') not in maintenance.DEPENDENCIES['analytics']


def test_catalog_scan_rejects_writer_before_sql_and_guards_schema_discovery(store, monkeypatch):
    seed(store)
    repo = ListeningAnalyticsRepo(store)

    class NoSQL:
        def execute(self, *args):
            pytest.fail('Writer rejection must happen before schema discovery')

    with monkeypatch.context() as instrument:
        instrument.setattr(store, 'conn', NoSQL())
        with pytest.raises(RuntimeError, match='private worker snapshot'):
            repo.catalog_rows()

    with store.read_snapshot() as snapshot:
        repo = ListeningAnalyticsRepo(snapshot.store)
        connection, lock = repo.conn, repo._lock
        queries = []

        class CheckedConnection:
            def execute(self, sql, *args):
                assert lock.held_by_current_thread
                queries.append(sql)
                return connection.execute(sql, *args)

        with monkeypatch.context() as instrument:
            instrument.setattr(snapshot.store, 'conn', CheckedConnection())
            stream = repo.catalog_rows()
            rows = next(stream)
            assert {row['identity_key'] for row in rows} == {'a', 'b', 'c'}
            assert not lock.held_by_current_thread
            assert queries and all(sql.lstrip().startswith(('SELECT', 'WITH discoveries AS')) for sql in queries)
            stream.close()
