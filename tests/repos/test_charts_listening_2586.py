"""Verify #2586 eligible_listening_evidence optimization, ChartsRepo parity/plans, and StoryPreparation deduplication."""
from contextlib import ExitStack, contextmanager
import datetime as dt
import json
from types import SimpleNamespace

from yt_playlist.controllers.story_preparation import StoryPreparation
from yt_playlist.core.migrations import optimize_eligible_listening_evidence
from yt_playlist.core.worker_coordinator import WorkerCoordinator
from yt_playlist.repos import artist_catalog as artists
from yt_playlist.repos import listening_writes as listening
from yt_playlist.repos import recording_library
from yt_playlist.repos.catalog_query import playable_tracks_sql
from yt_playlist.repos.charts import _day_bound
from yt_playlist.repos.recording_library import TRACKS_SQL as LIBRARY_TRACKS_SQL


def _plan_lines(conn, sql, params=()):
    return [row[-1] for row in conn.execute('EXPLAIN QUERY PLAN ' + sql, params)]


def _seed_listening_dataset(store):
    first = store.accounts.upsert_account('First', None, True)
    second = store.accounts.upsert_account('Second', None, False)
    with store.conn:
        listening.calendar(store.conn, first, 'UTC')
        listening.calendar(store.conn, second, 'UTC')

    e1 = store.tracks.upsert_track('vid_c1', 'Alpha Track', 'Alpha Artist',
                                   album='Alpha Album', album_browse_id='MPRE_c1', duration_s=180)
    e2 = store.tracks.upsert_track('vid_c2', 'Beta Track', 'Beta Artist',
                                   album='Beta Album', album_browse_id='MPRE_c2', duration_s=200)
    e3 = store.tracks.upsert_track('vid_c3', 'Gamma Track', 'Alpha Old',
                                   album='Alpha Album', album_browse_id='MPRE_c1', duration_s=210)
    # Catalog-only non-library track with metadata + non-eligible play must stay excluded from Library Charts (#1363).
    store.tracks.observe_track('vid_nonlib_2586', 'Discovered Only', 'Outside Artist',
                               album='Outside Album', duration_s=190)

    with store.conn:
        for vid, url, genre, year in (
            ('vid_c1', 'https://thumb/1', 'Dream Pop', '2014'),
            ('vid_c2', 'https://thumb/2', 'Shoestring Pop', '1997'),
            ('vid_c3', 'https://thumb/3', 'Dream Pop', '2016'),
            ('vid_nonlib_2586', 'https://thumb/outside', 'Dream Pop', '2020'),
        ):
            store.conn.execute('UPDATE track_sources SET thumbnail=?,effective_thumbnail=?,effective_mb_year=? WHERE video_id=?',
                               (url, url, year, vid))
            store.conn.execute(
                'UPDATE recordings SET effective_unresolved_genre=? '
                'WHERE id=(SELECT recording_id FROM track_sources WHERE video_id=?)',
                (genre, vid),
            )
        r_local = store.conn.execute(
            "INSERT INTO recordings(identity_key,effective_title,effective_artist,effective_genre_key,effective_unresolved_genre) "
            "VALUES ('local c4|local artist','Local C4','Local Artist',NULL,'Dream Pop') RETURNING id"
        ).fetchone()[0]
        local_e = store.conn.execute(
            "INSERT INTO track_sources(recording_id,video_id,source_ref,title,artist,thumbnail,"
            "source_type,local_id,local_root,local_path,local_present,available,library_origin,library_added_at) "
            "VALUES (?,NULL,NULL,'Local C4','Local Artist','https://thumb/local','local','loc-2586','/music','c4.mp3',1,1,'local_music',100.0) "
            "RETURNING id",
            (r_local,),
        ).fetchone()[0]
        canon_a = artists.ensure(store.conn, 'Alpha Artist')
        dup_a = artists.ensure(store.conn, 'Alpha Old', provider='youtube', provider_id='DUP_2586')
        store.conn.execute(
            'UPDATE artists SET redirect_artist_id=?, redirect_created_at=1.0 WHERE id=?',
            (canon_a, dup_a),
        )
        store.conn.execute('DELETE FROM entry_artists WHERE entry_id=?', (e3,))
        store.conn.execute(
            "INSERT INTO entry_artists VALUES (?,0,?,'Alpha Old','controlled')",
            (e3, dup_a),
        )

    def _info(entry_id):
        return store.conn.execute(
            'SELECT r.id, r.identity_key FROM track_sources s '
            'JOIN recordings r ON r.id=s.recording_id WHERE s.id=?',
            (entry_id,),
        ).fetchone()

    r1, k1 = _info(e1)
    r2, k2 = _info(e2)
    r3, k3 = _info(e3)
    r_nonlib, k_nonlib = store.conn.execute(
        "SELECT r.id, r.identity_key FROM track_sources s "
        "JOIN recordings r ON r.id=s.recording_id WHERE s.video_id='vid_nonlib_2586'"
    ).fetchone()
    _, k_local = _info(local_e)

    store.history.import_play_events(first, [
        (k1, 'vid_c1', 1704067200.0),   # 2024-01-01
        (k1, 'vid_c1', 1704153600.0),   # 2024-01-02
        (k2, 'vid_c2', 1704240000.0),   # 2024-01-03
        (k3, 'vid_c3', 1704326400.0),   # 2024-01-04
    ], source='live')
    store.history.import_play_events(first, [(k_nonlib, 'vid_nonlib_2586', 1704326400.0)], source='live')
    with store.conn:
        store.conn.execute("UPDATE play_events SET is_generated=1 WHERE recording_id=?", (r_nonlib,))
        recording_library.refresh(store.conn, (r_nonlib,))

    # Second account: generated play suppresses ytm_history on 2024-01-05 for k1 unless independent rescues k2.
    store.history.import_play_events(second, [
        (k1, 'vid_c1', 1704412800.0),
        (k2, 'vid_c2', 1704412800.0),
    ], source='live')
    with store.conn:
        store.conn.execute(
            'UPDATE play_events SET is_generated=1 WHERE account_id=? AND played_at=?',
            (second, 1704412800.0),
        )
        listening.observe_day(store.conn, second, k1, '2024-01-05', 'ytm_history', 'UTC', 100)
        listening.observe_day(store.conn, second, k2, '2024-01-05', 'ytm_history', 'UTC', 100)
        listening.observe_day(store.conn, second, k2, '2024-01-05', 'independent', 'UTC', 100)
        # Same-day multiple sources (exact + observation) collapse to 1 day.
        listening.observe_day(store.conn, first, k1, '2024-01-01', 'ytm_history', 'UTC', 100)
        # Legacy unknown observation earlier than all exact events.
        store.conn.execute(
            "INSERT INTO listening_observations(account_id,raw_identity_key,recording_id,"
            "unresolved_subject_key,source_day,day,source,timezone,precision,"
            "first_observed_at,last_observed_at,capture_id,capture_item_id) "
            "VALUES (?,NULL,?,NULL,NULL,'2023-12-20','takeout',NULL,'legacy_unknown',10,10,99,99)",
            (second, r2),
        )
        # Null-account local listen on 2024-01-06.
        cur = store.conn.execute(
            "INSERT INTO play_events(account_id,raw_identity_key,recording_id,unresolved_subject_key,"
            "video_id,played_at,playlist_ytm_id,membership_ref_id,like_status,is_generated,day,"
            "local_entry_id,local_capture_id,local_recording_reference,local_timezone,audible_s) "
            "VALUES (NULL,?,?,NULL,NULL,1704499200.0,NULL,NULL,NULL,0,'2024-01-06',?,?,?,'UTC',120.0)",
            (k_local, r_local, local_e, '3' * 36, '4' * 36),
        )
        store.conn.execute("INSERT INTO play_event_sources(event_id,source) VALUES (?,'local')", (cur.lastrowid,))
        # Unresolved observation (suppressed vs independent).
        listening.observe_day(store.conn, second, 'unres|c5', '2024-01-07', 'ytm_history', 'UTC', 100)

    return {'first': first, 'second': second, 'k1': k1, 'k2': k2, 'k3': k3, 'k_nonlib': k_nonlib}


def _legacy_charts_baseline(conn, *, since=None, until=None, limit=100):
    bounds = '(:since IS NULL OR hi.day_ts>=:since) AND (:until IS NULL OR hi.day_ts<:until)'
    hb = conn.execute('SELECT MIN(day_ts) lo, MAX(day_ts) hi FROM listening_days').fetchone()
    lo_hi = (None, None) if hb is None or hb['lo'] is None else (hb['lo'], hb['hi'])

    playable_lib = playable_tracks_sql(LIBRARY_TRACKS_SQL)
    top_tracks = [
        {'recording_id': r['recording_id'], 'title': r['title'], 'artist': r['artist'],
         'video_id': r['vid'], 'thumbnail': r['thumb'], 'plays': r['c']}
        for r in conn.execute(
            'WITH plays AS MATERIALIZED (SELECT CAST(identity_key AS TEXT) identity_key,COUNT(*) c '
            'FROM listening_days WHERE (:since IS NULL OR day_ts>=:since) GROUP BY identity_key), '
            f'names AS (SELECT identity_key,recording_id,title,artist,video_id vid,thumbnail thumb FROM ({playable_lib})) '
            'SELECT n.recording_id,n.title,n.artist,n.vid,n.thumb,p.c FROM plays p '
            "JOIN names n ON n.identity_key=p.identity_key WHERE n.title<>'' "
            'ORDER BY p.c DESC,n.title LIMIT :limit',
            {'since': since, 'limit': limit},
        )
    ]
    top_artists = [
        {'artist': r['artist'], 'artist_id': r['artist_id'], 'browse': r['browse'],
         'plays': r['total'], 'thumbnail': r['thumb']}
        for r in conn.execute(
            'WITH plays AS MATERIALIZED (SELECT CAST(identity_key AS TEXT) identity_key,COUNT(*) c '
            'FROM listening_days WHERE (:since IS NULL OR day_ts>=:since) GROUP BY identity_key), '
            f'names AS (SELECT t.identity_key,ta.artist_id,MIN(t.thumbnail) thumb FROM ({LIBRARY_TRACKS_SQL}) t '
            'JOIN entry_artists ta ON ta.entry_id=t.id GROUP BY t.identity_key,ta.artist_id), '
            'ranked AS (SELECT n.artist_id,SUM(p.c) total,MIN(n.thumb) thumb FROM names n '
            'LEFT JOIN plays p ON p.identity_key=n.identity_key GROUP BY n.artist_id HAVING SUM(p.c)>0) '
            'SELECT a.name artist,a.id artist_id,ap.provider_id browse,n.total,n.thumb '
            'FROM ranked n JOIN artists a ON a.id=n.artist_id '
            "LEFT JOIN artist_provider_ids ap ON ap.artist_id=a.id AND ap.provider='youtube' "
            "WHERE a.name<>'' GROUP BY a.id ORDER BY n.total DESC,a.name LIMIT :limit",
            {'since': since, 'limit': limit},
        )
    ]
    dist_genre = {
        r['cat']: r['c'] for r in conn.execute(
            "WITH ident AS (SELECT identity_key, MIN(NULLIF(genre,'')) cat "
            f'FROM ({LIBRARY_TRACKS_SQL}) GROUP BY identity_key) '
            'SELECT i.cat, COUNT(*) c FROM listening_days hi JOIN ident i ON i.identity_key=hi.identity_key '
            f'WHERE i.cat IS NOT NULL AND {bounds} GROUP BY i.cat',
            {'since': since, 'until': until},
        )
    }
    return {'bounds': lo_hi, 'top_tracks': top_tracks, 'top_artists': top_artists, 'dist_genre': dist_genre}


def test_day_bound_matches_sqlite_noon_cutoffs(store):
    day_noon = store.conn.execute("SELECT CAST(strftime('%s', '2024-01-03 12:00:00') AS REAL)").fetchone()[0]
    assert _day_bound(day_noon - 0.001) == '2024-01-03'
    assert _day_bound(day_noon) == '2024-01-03'
    assert _day_bound(day_noon + 0.001) == '2024-01-04'
    assert _day_bound(-1e12) == '0000-01-01'
    assert _day_bound(1e12) == '9999-12-32'


def test_eligible_listening_evidence_and_charts_queries_match_legacy_bit_for_bit(store):
    info = _seed_listening_dataset(store)

    new_evidence = [tuple(r) for r in store.conn.execute(
        'SELECT * FROM eligible_listening_evidence ORDER BY evidence_id, account_id, identity_key, day'
    )]
    new_days = [tuple(r) for r in store.conn.execute(
        'SELECT * FROM listening_days ORDER BY account_id, identity_key, day'
    )]

    # Cutoffs bracketing noon on 2024-01-02 and 2024-01-05 (plus exact noon equality).
    noon_jan02 = store.conn.execute("SELECT CAST(strftime('%s', '2024-01-02 12:00:00') AS REAL)").fetchone()[0]
    noon_jan05 = store.conn.execute("SELECT CAST(strftime('%s', '2024-01-05 12:00:00') AS REAL)").fetchone()[0]

    legacy_all = _legacy_charts_baseline(store.conn)
    legacy_win = _legacy_charts_baseline(store.conn, since=noon_jan02, until=noon_jan05)

    assert store.charts.history_bounds() == legacy_all['bounds']
    assert store.charts.top_tracks(100) == legacy_all['top_tracks']
    assert store.charts.top_tracks(100, since=noon_jan02) == legacy_win['top_tracks']
    assert store.charts.top_artists(100) == legacy_all['top_artists']
    assert store.charts.top_artists(100, since=noon_jan02) == legacy_win['top_artists']
    assert store.charts.listen_distribution('genre') == legacy_all['dist_genre']
    assert store.charts.listen_distribution('genre', since=noon_jan02, until=noon_jan05) == legacy_win['dist_genre']

    # Non-library catalog track stays excluded (#1363) from Charts outputs.
    assert all(row['artist'] != 'Outside Artist' for row in store.charts.top_tracks(100))
    assert all(row['artist'] != 'Outside Artist' for row in store.charts.top_artists(100))
    assert 'Outside Artist' not in store.charts.story_activity(noon_jan02)['artist']

    # Spot-check album / year / artist distributions + story queries against legacy view before dropping view.
    all_dims = {d: store.charts.listen_distribution(d, since=noon_jan02, until=noon_jan05)
                for d in ('album', 'artist', 'year')}
    assert set(all_dims['album']) and set(all_dims['artist']) and set(all_dims['year'])

    story_act = store.charts.story_activity(noon_jan02)
    assert 'Alpha Artist' in story_act['artist'] and 'Alpha Old' in story_act['artist']
    story_artist = store.charts.story_tracks(since=noon_jan02, artist='Alpha Artist')
    story_genre = store.charts.story_tracks(since=noon_jan02, genres=('Dream Pop',))
    genre_rep = store.charts.genre_representative(('Dream Pop',))
    assert [r['key'] for r in story_artist]
    assert info['k_nonlib'] not in {r['key'] for r in story_genre}
    assert genre_rep == {'artist': 'Alpha Artist', 'thumbnail': 'https://thumb/1'}

    # Reinstall legacy pre-C381 eligible_listening_evidence view and verify bit-for-bit parity.
    store.conn.execute('DROP VIEW eligible_listening_evidence')
    store.conn.execute(optimize_eligible_listening_evidence.LEGACY_ELIGIBLE_LISTENING_EVIDENCE_SQL)
    legacy_evidence = [tuple(r) for r in store.conn.execute(
        'SELECT * FROM eligible_listening_evidence ORDER BY evidence_id, account_id, identity_key, day'
    )]
    legacy_days = [tuple(r) for r in store.conn.execute(
        'SELECT * FROM listening_days ORDER BY account_id, identity_key, day'
    )]
    assert new_evidence == legacy_evidence
    assert new_days == legacy_days


def test_c381_and_charts_query_plans_eliminate_unindexed_scans(store):
    _seed_listening_dataset(store)

    indexes = {
        row[0] for row in store.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='listening_observations'"
        )
    }
    assert 'ix_listening_observation_day' in indexes

    # 1. eligible_listening_evidence probes must use indexed UNION ALL branches, never unindexed SCAN play_events / listening_observations.
    ev_plan = _plan_lines(store.conn, 'SELECT * FROM eligible_listening_evidence')
    assert not any(line in ('SCAN p', 'SCAN i') or line.startswith('SCAN i ') for line in ev_plan), ev_plan
    assert any('ix_play_event_account_recording_day' in line for line in ev_plan), ev_plan
    assert any('ix_play_event_account_unresolved_day' in line for line in ev_plan), ev_plan
    assert any('ix_listening_observation_account_recording_day' in line for line in ev_plan), ev_plan
    assert any('ix_listening_observation_unresolved_day' in line for line in ev_plan), ev_plan

    # 2. Bounded queries push day range directly onto ix_play_event_day and ix_listening_observation_day with zero SCAN p / SCAN i.
    bounded_ev_plan = _plan_lines(
        store.conn,
        "SELECT account_id, identity_key, day FROM eligible_listening_evidence WHERE day>='2024-01-02'",
    )
    assert not any(line.startswith(('SCAN p', 'SCAN i')) for line in bounded_ev_plan), bounded_ev_plan
    assert any('ix_play_event_day' in line for line in bounded_ev_plan), bounded_ev_plan
    assert any('ix_listening_observation_day' in line for line in bounded_ev_plan), bounded_ev_plan

    # 3. history_bounds subqueries use LIMIT 1 index seeks without TEMP B-TREE FOR GROUP BY.
    pe_plan = _plan_lines(
        store.conn,
        'SELECT p.day FROM play_events p INDEXED BY ix_play_event_day '
        'WHERE p.day IS NOT NULL AND coalesce(p.is_generated,0)=0 '
        'AND EXISTS (SELECT 1 FROM play_event_sources ps WHERE ps.event_id=p.id) '
        'ORDER BY p.day ASC LIMIT 1',
    )
    assert any('ix_play_event_day' in line for line in pe_plan), pe_plan
    assert not any('TEMP B-TREE' in line for line in pe_plan), pe_plan

    # 4. _story_track_rows scopes listening queries to candidate identity keys (no full play_events/listening_observations scan).
    captured_plans = []
    orig_execute = store.conn.execute

    class CaptureConn:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def execute(self, sql, params=()):
            if 'ORDER BY recent_plays DESC' in sql:
                captured_plans.append(_plan_lines(self._inner, sql, params))
            return self._inner.execute(sql, params)

    repo = type(store.charts.repository)(SimpleNamespace(
        conn=CaptureConn(store.conn),
        _lock=store._lock,
        _read_only=True,
        album_tracks_table='album_tracks',
        entry_artists_table='entry_artists',
    ))
    with repo.story_track_rows(since=1704153600.0, artist='Alpha Artist') as rows:
        list(rows)
    assert len(captured_plans) == 1
    assert any('MULTI-INDEX OR' in line for line in captured_plans[0]), captured_plans[0]


def test_story_preparation_reuses_activity_and_corpus_within_publish_pool():
    calls = {'activity': 0, 'corpus': 0}

    class SpyCharts:
        def story_activity(self, since):
            calls['activity'] += 1
            return {'artist': {}, 'genre': {}, 'recordings': {}, 'artist_ids': {}}

        def corpus_distribution(self, dimension):
            calls['corpus'] += 1
            return {'Rock': 5, 'Pop': 5}

        def top_artists(self, limit=100, since=None):
            return []

        def listen_distribution(self, dimension, since=None, until=None):
            return {}

        def artist_thumbnail(self, artist):
            return None

        def genre_representative(self, genres):
            return None

        def story_tracks(self, *, since, artist=None, genres=(), limit=3):
            return []

    class FakeProposals:
        def get_proposals(self, surface):
            return None

        @contextmanager
        def prepare_home(self, encoded, now, *, surface):
            yield 'pub'

        def publish_home(self, pub, *, input_revision=None):
            pass

    @contextmanager
    def snapshot():
        yield SimpleNamespace(inputs=prep, revision=1, publish=lambda fn: (fn(), True)[1])

    wiki = SimpleNamespace(get=lambda key: None, is_fresh=lambda r, n: False, should_refresh=lambda k, r, n: False)
    prep = StoryPreparation(
        charts=SpyCharts(),
        genres=SimpleNamespace(feature_axes=lambda items: {}),
        wiki=wiki,
        proposals=FakeProposals(),
        ledger=SimpleNamespace(story_views=lambda: {}),
        leans=lambda now: {},
        snapshot=snapshot,
    )

    prep.publish_pool(10_000.0)
    assert calls == {'activity': 1, 'corpus': 1}


def test_charts_repo_runs_cleanly_inside_worker_coordinator_background_turn(store):
    _seed_listening_dataset(store)
    coordinator = WorkerCoordinator(store)
    try:
        def background_turn():
            assert store.charts.history_bounds()[0] is not None
            assert store.charts.top_tracks(10)
            assert store.charts.top_artists(10)
            assert store.charts.listen_distribution('genre')
            assert store.charts.listen_distribution('album', since=1704153600.0)
            assert store.charts.album_browse_ids()
            assert store.charts.album_labels()
            assert store.charts.artist_labels()
            assert store.charts.playlist_labels() is not None
            assert store.charts.artist_thumbnail('Alpha Artist') == 'https://thumb/1'
            assert store.charts.genre_representative(('Dream Pop',)) is not None
            activity = store.charts.story_activity(1704153600.0)
            assert activity['artist']
            with ExitStack():
                assert store.charts.story_tracks(since=1704153600.0, artist='Alpha Artist')
                assert store.charts.story_tracks(since=1704153600.0, genres=('Dream Pop',))
            return True

        assert coordinator.submit(background_turn, name='rec: recent listening stories').result(5) is True
    finally:
        coordinator.shutdown()
        assert coordinator.join(5)
