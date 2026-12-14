"""Verify #2592 Home query scoping, Mix tapes positions materialization, and Library scope parity."""
import datetime as dt
from threading import RLock
from types import SimpleNamespace

from yt_playlist.core.activity import interrupt_query
from yt_playlist.repos import listening_writes as listening, recommendation_publications
from yt_playlist.repos.album_queries import SAVED, TRACK_LINKS
from yt_playlist.repos.catalog_query import playable_source_sql


def _album(browse, **kw):
    return {
        'browse': browse,
        'title': kw.get('title', 'Title ' + browse),
        'artist': kw.get('artist', 'Artist'),
        'year': kw.get('year'),
        'type': kw.get('type', 'Album'),
        'thumbnail': kw.get('thumbnail'),
    }


def _vm_steps(store, operation):
    steps = 0

    def handler():
        nonlocal steps
        steps += 1000
        return 0

    with store._lock:
        store.conn.set_progress_handler(handler, 1000)
        try:
            result = operation()
        finally:
            store.conn.set_progress_handler(interrupt_query, 1000)
    return result, steps


def _seed_unrelated_history(store, count=1500, *, day_ts=86400):
    account = store.accounts.upsert_account('Noise', None, False)
    with store.conn:
        listening.calendar(store.conn, account, 'UTC')
        rows = [(f'noise-{i}|artist', f'Noise {i}', 'Artist') for i in range(count)]
        store.conn.executemany(
            'INSERT INTO recordings(identity_key,title,artist,effective_title,effective_artist) VALUES (?,?,?,?,?)',
            [(k, t, a, t, a) for k, t, a in rows],
        )
        day = listening.day_at(day_ts, 'UTC')
        for offset, (key, _, _) in enumerate(rows):
            ev = listening.append_event(store.conn, account, key, day_ts + offset)
            listening.project_event(store.conn, ev, account, day_ts + offset, timezone='UTC', source='live')
            listening.observe_day(store.conn, account, key, day, 'independent', 'UTC', day_ts + offset)


def test_album_listening_summary_parity_and_bounded_scan(store):
    first = store.accounts.upsert_account('Main', None, True)
    second = store.accounts.upsert_account('Second', 'brand2', False)
    with store.conn:
        listening.calendar(store.conn, first, 'UTC')
        listening.calendar(store.conn, second, 'UTC')

    e1 = store.tracks.upsert_track('v1', 'Track One', 'Artist', 'Album A', 180, album_browse_id='ALB_A')
    e2 = store.tracks.upsert_track('v2', 'Track Two', 'Artist', 'Album A', 200, album_browse_id='ALB_A')
    e3 = store.tracks.upsert_track('v3', 'Other Track', 'Artist', 'Album B', 210, album_browse_id='ALB_B')
    k1 = store.tracks.catalog_subject(e1)['identity_key']
    k2 = store.tracks.catalog_subject(e2)['identity_key']
    k3 = store.tracks.catalog_subject(e3)['identity_key']

    store.collection.cache_album_tracklist(
        'ALB_A', 'Album A', 'Artist', None, [],
        entries=[{'entry_id': e1, 'track_number': 1}, {'entry_id': e2, 'track_number': 2}],
    )
    store.collection.cache_album_tracklist(
        'ALB_EMPTY', 'Empty Album', 'Artist', None, [], entries=[],
    )
    # Non-library observed song must not affect requested album counts.
    k_out = store.tracks.observe_track('v_outside', 'Outside Song', 'Other', album='Outside', duration_s=150)

    day1, day2, day3 = 86400, 2 * 86400, 3 * 86400
    # k1: 2 exact plays on day2 (1 generated, 1 organic) + 1 fallback day on day1 + second account fallback on day2
    store.history.record_history_plays(first, day1, [(k1, 'today')], source_timezone='UTC')
    store.history.record_history_plays(first, day2, [(k1, 'today')], source_timezone='UTC')
    store.history.record_history_plays(second, day2, [(k1, 'today')], source_timezone='UTC')
    store.history.record_play_event(first, k1, 'v1', day2 + 100, source_timezone='UTC', context_choice=False)
    store.history.record_play_event(first, k1, 'v1', day2 + 200, source_timezone='UTC', context_choice=True)
    # k2: only generated exact play on day3 + ytm_history observation on same day
    store.history.record_play_event(first, k2, 'v2', day3 + 50, source_timezone='UTC', context_choice=True)
    with store.conn:
        listening.observe_day(store.conn, first, k2, listening.day_at(day3, 'UTC'), 'ytm_history', 'UTC', day3 + 10)
    # k3 and outside track have extra plays
    store.history.record_history_plays(first, day1, [(k3, 'today'), (k_out, 'today')], source_timezone='UTC')
    # Add an unresolved exact + coarse observation for an album_tracks legacy_track_key
    with store.conn:
        tracklist_id = store.conn.execute(
            "SELECT a.current_tracklist_id FROM albums a JOIN album_provider_ids p ON p.album_id=a.id "
            "WHERE p.provider='youtube' AND p.provider_id='ALB_A'"
        ).fetchone()[0]
        store.conn.execute(
            "INSERT INTO album_track_occurrences(tracklist_id, position, track_number, raw_identity_key, resolution_status) "
            "VALUES (?, 2, 3, 'legacy only|artist', 'unresolved')",
            (tracklist_id,),
        )
        ev = listening.append_event(store.conn, first, 'legacy only|artist', day1 + 500)
        listening.project_event(store.conn, ev, first, day1 + 500, timezone='UTC', source='live')
        listening.observe_day(store.conn, first, 'legacy only|artist', listening.day_at(day2, 'UTC'),
                              'independent', 'UTC', day2 + 50)

    def legacy_summary(browse_ids):
        placeholders = ','.join('?' for _ in browse_ids)
        rows = store.conn.execute(
            "WITH membership AS MATERIALIZED ("
            "SELECT DISTINCT p.provider_id browse,"
            "COALESCE(r.identity_key,er.identity_key,at.legacy_track_key) key,COALESCE(f.complete,0) complete "
            f"FROM album_provider_ids p JOIN {store.collection.repository.album_tracks_table} at ON at.album_id=p.album_id "
            "LEFT JOIN (SELECT a.id album_id,t.fetched_at,1 complete FROM albums a "
            "JOIN album_tracklists t ON t.id=a.current_tracklist_id WHERE t.status='complete') f ON f.album_id=p.album_id "
            "LEFT JOIN recordings r ON r.id=at.recording_id "
            "LEFT JOIN track_sources e ON e.id=at.entry_id "
            "LEFT JOIN recordings er ON er.id=e.recording_id "
            f"WHERE p.provider='youtube' AND p.provider_id IN ({placeholders}) "
            "AND (coalesce(f.complete,0)=0 OR at.is_full=1)"
            "), requested AS MATERIALIZED (SELECT DISTINCT key FROM membership WHERE key IS NOT NULL),"
            "exact_days AS MATERIALIZED (SELECT CAST(pe.identity_key AS TEXT) identity_key,pe.account_id,c.day "
            "FROM play_event_subjects pe JOIN play_event_calendar c ON c.event_id=pe.id "
            "WHERE pe.identity_key IN (SELECT key FROM requested)),"
            "exact AS (SELECT pe.identity_key,COUNT(*) n FROM play_event_subjects pe "
            "WHERE pe.identity_key IN (SELECT key FROM requested) GROUP BY pe.identity_key),"
            "fallback AS (SELECT d.identity_key,COUNT(*) n FROM listening_days d "
            "WHERE d.identity_key IN (SELECT key FROM requested) "
            "AND NOT EXISTS(SELECT 1 FROM exact_days pe "
            "WHERE pe.identity_key=d.identity_key AND pe.account_id=d.account_id AND pe.day=d.day) "
            "GROUP BY d.identity_key) "
            "SELECT m.browse,COUNT(m.key) tracks,MAX(m.complete) complete,"
            "SUM(COALESCE(e.n,0)+COALESCE(d.n,0)) plays FROM membership m "
            "LEFT JOIN exact e ON e.identity_key=m.key LEFT JOIN fallback d ON d.identity_key=m.key "
            "GROUP BY m.browse",
            browse_ids,
        ).fetchall()
        return {
            **{b: {'plays': 0, 'tracks': 0, 'complete': False} for b in browse_ids},
            **{r['browse']: {'plays': r['plays'], 'tracks': r['tracks'], 'complete': bool(r['complete'])} for r in rows},
        }

    targets = ['ALB_A', 'ALB_B', 'ALB_EMPTY', 'ALB_MISSING']
    before, small_steps = _vm_steps(store, lambda: store.collection.album_listening_summary(targets))
    assert before == legacy_summary(targets)
    assert before['ALB_A'] == {'plays': 6, 'tracks': 3, 'complete': True}
    assert before['ALB_B'] == {'plays': 1, 'tracks': 1, 'complete': False}

    _seed_unrelated_history(store, 1500)
    after, large_steps = _vm_steps(store, lambda: store.collection.album_listening_summary(targets))
    assert after == before
    assert large_steps <= small_steps * 2 + 1000


def test_saved_albums_recency_parity_and_bounded_scan(store):
    account = store.accounts.upsert_account('Main', None, True)
    with store.conn:
        listening.calendar(store.conn, account, 'UTC')

    store.collection.add_saved_album(_album('GEN_ONLY', title='Generated'))
    store.collection.add_saved_album(_album('COARSE', title='Coarse'))
    store.collection.add_saved_album(_album('MIXED', title='Mixed'))
    store.collection.add_saved_album(_album('UNPLAYED', title='Unplayed'))
    store.collection.add_saved_album(_album('EMPTY', title='Empty'))

    e_gen = store.tracks.upsert_track('vg', 'Gen Song', 'Art', 'Generated', 180, album_browse_id='GEN_ONLY')
    e_coarse = store.tracks.upsert_track('vc', 'Coarse Song', 'Art', 'Coarse', 180, album_browse_id='COARSE')
    e_mix = store.tracks.upsert_track('vm', 'Mix Song', 'Art', 'Mixed', 180, album_browse_id='MIXED')
    store.tracks.upsert_track('vu', 'Unplayed Song', 'Art', 'Unplayed', 180, album_browse_id='UNPLAYED')
    # Unsaved album + non-Library track must be excluded.
    e_unsaved = store.tracks.upsert_track('vuns', 'Unsaved Song', 'Art', 'Unsaved', 180, album_browse_id='UNSAVED')
    k_out = store.tracks.observe_track('vnonlib', 'NonLib', 'Other', album='Outside', duration_s=180)

    k_gen = store.tracks.catalog_subject(e_gen)['identity_key']
    k_coarse = store.tracks.catalog_subject(e_coarse)['identity_key']
    k_mix = store.tracks.catalog_subject(e_mix)['identity_key']
    k_unsaved = store.tracks.catalog_subject(e_unsaved)['identity_key']

    day1, day2 = 10 * 86400, 20 * 86400
    store.history.record_play_event(account, k_gen, 'vg', day2 + 500, source_timezone='UTC', context_choice=True)
    store.history.record_history_plays(account, day1, [(k_coarse, 'today')], source_timezone='UTC')
    store.history.record_play_event(account, k_mix, 'vm', day1 + 100, source_timezone='UTC', context_choice=False)
    store.history.record_play_event(account, k_mix, 'vm', day2 + 900, source_timezone='UTC', context_choice=True)
    store.history.record_play_event(account, k_unsaved, 'vuns', day2 + 999, source_timezone='UTC', context_choice=False)
    store.history.record_play_event(account, k_out, 'vnonlib', day2 + 999, source_timezone='UTC', context_choice=False)

    def legacy_recency(include_generated, browse_ids=None):
        activity = (
            'SELECT identity_key,played_at at FROM play_event_subjects UNION ALL '
            'SELECT identity_key,day_ts+86400 FROM listening_days'
            if include_generated else 'SELECT identity_key,at FROM listening_activity'
        )
        if browse_ids is not None:
            placeholders = ','.join('?' for _ in browse_ids)
            return dict(store.conn.execute(
                'WITH selected AS MATERIALIZED (SELECT p.provider_id browse_id,r.identity_key '
                'FROM (SELECT provider,provider_id,album_id FROM album_provider_ids WHERE is_primary=1) p '
                'JOIN saved_album_memberships m ON m.album_id=p.album_id '
                'LEFT JOIN album_tracks a ON a.album_id=p.album_id '
                'LEFT JOIN track_sources t ON t.id=a.entry_id LEFT JOIN recordings r ON r.id=t.recording_id '
                f"WHERE p.provider='youtube' AND p.provider_id IN ({placeholders})), "
                f'recent AS (SELECT identity_key,MAX(at) at FROM ({activity}) '
                'WHERE identity_key IN (SELECT identity_key FROM selected) GROUP BY identity_key) '
                'SELECT s.browse_id,MAX(r.at) FROM selected s '
                'LEFT JOIN recent r ON r.identity_key=s.identity_key GROUP BY s.browse_id',
                browse_ids,
            ))
        return {
            r[0]: r[1]
            for r in store.conn.execute(
                f'SELECT sa.browse_id,MAX(hi.at) FROM {SAVED} sa '
                f'LEFT JOIN {TRACK_LINKS} a ON a.browse_id=sa.browse_id '
                'LEFT JOIN catalog_tracks t ON t.id=a.entry_id '
                f'LEFT JOIN (SELECT CAST(identity_key AS TEXT) identity_key,MAX(at) at FROM ({activity}) '
                'GROUP BY identity_key) hi ON hi.identity_key=t.identity_key GROUP BY sa.browse_id'
            ).fetchall()
        }

    requested = ['GEN_ONLY', 'COARSE', 'MIXED', 'UNPLAYED', 'EMPTY', 'UNSAVED', 'MISSING']
    for include_generated in (False, True):
        assert store.collection.saved_albums_recency(include_generated=include_generated) == legacy_recency(include_generated)
        assert store.collection.saved_albums_recency(
            include_generated=include_generated, browse_ids=requested
        ) == legacy_recency(include_generated, requested)

    assert store.collection.saved_albums_recency(include_generated=False)['GEN_ONLY'] is None
    assert store.collection.saved_albums_recency(include_generated=True)['GEN_ONLY'] == day2 + 500.0
    assert store.collection.saved_albums_recency(include_generated=False)['COARSE'] == dt.datetime(
        1970, 1, 11, 12, tzinfo=dt.timezone.utc
    ).timestamp()
    assert store.collection.saved_albums_recency(include_generated=True)['COARSE'] == dt.datetime(
        1970, 1, 11, 12, tzinfo=dt.timezone.utc
    ).timestamp() + 86400
    assert 'UNSAVED' not in store.collection.saved_albums_recency(include_generated=True, browse_ids=requested)

    _, small_steps = _vm_steps(
        store, lambda: store.collection.saved_albums_recency(include_generated=True, browse_ids=['GEN_ONLY'])
    )
    _seed_unrelated_history(store, 1500)
    store._memo_cache.clear() if hasattr(store, '_memo_cache') else None
    after, large_steps = _vm_steps(
        store,
        lambda: store.collection.saved_albums_recency(include_generated=True, browse_ids=['COARSE', 'MIXED']),
    )
    assert after == {
        'COARSE': legacy_recency(True, ['COARSE'])['COARSE'],
        'MIXED': day2 + 900.0,
    }
    assert large_steps <= small_steps * 2 + 1000


def test_complete_rank_rows_materializes_scoped_positions_and_preserves_ranks(store):
    account = store.accounts.upsert_account('Main', None, True)
    pid = store.playlists.upsert_playlist(account, 'PL1', 'Owned', 0, 'h', 0)
    e1 = store.tracks.upsert_track('v1', 'First', 'Artist A', 'Album A', 180)
    e2 = store.tracks.upsert_track('v2', 'Second', 'Artist B', 'Album B', 200)
    e3 = store.tracks.upsert_track('v3', 'Fresh Song', 'Artist C', 'Album C', 210)
    store.playlists.set_playlist_tracks(pid, [e1, e2])
    r1 = store.tracks.catalog_subject(e1)['recording_id']
    r2 = store.tracks.catalog_subject(e2)['recording_id']
    r3 = store.tracks.catalog_subject(e3)['recording_id']

    # Non-library observed-only track (is_discovery=0, no saved source or eligible listen)
    k_out = store.tracks.observe_track('v_out', 'Not Library', 'Nobody', album='None', duration_s=190)
    r_out = store.conn.execute('SELECT id FROM recordings WHERE identity_key=?', (k_out,)).fetchone()[0]

    with store.conn:
        pool_exp = store.conn.execute(
            "INSERT INTO recommendation_pools(surface, mode_key, pool_key, purpose, eligible_count) "
            "VALUES ('home', 'all', 'explore', 'card', 4) RETURNING id"
        ).fetchone()[0]
        pool_wh = store.conn.execute(
            "INSERT INTO recommendation_pools(surface, mode_key, pool_key, purpose, eligible_count) "
            "VALUES ('home', 'all', 'wheelhouse', 'card', 2) RETURNING id"
        ).fetchone()[0]
        pool_fresh = store.conn.execute(
            "INSERT INTO recommendation_pools(surface, mode_key, pool_key, purpose, eligible_count) "
            "VALUES ('home', 'all', 'fresh', 'fresh', 2) RETURNING id"
        ).fetchone()[0]
        pool_unused = store.conn.execute(
            "INSERT INTO recommendation_pools(surface, mode_key, pool_key, purpose, eligible_count) "
            "VALUES ('unused', 'all', 'archive', 'card', 2) RETURNING id"
        ).fetchone()[0]

        # Insert unresolved raw_key gaps at rank 0 and rank 2 inside pool_exp so rank positions must be preserved.
        store.conn.executemany(
            'INSERT INTO recommendation_candidates(pool_id, recording_id, raw_key, order_key, score) VALUES (?,?,?,?,?)',
            [
                (pool_exp, None, 'unresolved-0', 0.0, 0.99),
                (pool_exp, r1, None, 1.0, 0.9),
                (pool_exp, None, 'unresolved-2', 2.0, 0.85),
                (pool_exp, r2, None, 3.0, 0.8),
                (pool_exp, r_out, None, 4.0, 0.7),
                (pool_wh, r2, None, 0.0, 0.95),
                (pool_wh, r1, None, 1.0, 0.75),
                (pool_fresh, r3, None, 0.0, 0.88),
                (pool_unused, r1, None, 0.0, 0.5),
            ],
        )

    # 1. Include overlapping selectors for pool_exp to verify DISTINCT pool_id avoids duplicate window rows.
    overlapping = [('home', 'all', 'explore'), ('home', None, 'explore'), ('home', 'all', 'wheelhouse')]
    rows = store.recommendations.complete_ranks(overlapping)
    assert [(r['slot'], r['recording_id'], r['rank'], r['score']) for r in rows] == [
        (0, r1, 1, 0.9),
        (0, r2, 3, 0.8),
        (0, r_out, 4, 0.7),
        (1, r1, 1, 0.9),
        (1, r2, 3, 0.8),
        (1, r_out, 4, 0.7),
        (2, r2, 0, 0.95),
        (2, r1, 1, 0.75),
    ]

    # 2. include_metadata=True with fresh_start excludes out-of-scope recording r_out (#1363)
    ranks_by_slot, facts = store.recommendations.complete_ranks(
        [('home', 'all', 'explore'), ('home', 'all', 'fresh')],
        include_metadata=True,
        fresh_start=1,
    )
    assert set(facts) == {r1, r2, r3}
    assert r_out not in facts
    assert [row[2:] for row in ranks_by_slot[0]] == [(1, 0.9, r1), (3, 0.8, r2)]
    assert [row[2:] for row in ranks_by_slot[1]] == [(0, 0.88, r3)]

    # 3. Verify EXPLAIN QUERY PLAN materializes positions and uses the index on recommendation_candidates.
    captured_plans = []

    class CaptureConn:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def execute(self, sql, params=()):
            if 'positions AS MATERIALIZED' in sql:
                captured_plans.append(
                    [row[-1] for row in self._inner.execute('EXPLAIN QUERY PLAN ' + sql, params)]
                )
            return self._inner.execute(sql, params)

    captured_repo = recommendation_publications.RecommendationPublicationsRepo(
        SimpleNamespace(conn=CaptureConn(store.conn), _lock=RLock(), _read_only=True)
    )
    captured_repo.complete_rank_rows(
        [('home', 'all', 'explore'), ('home', 'all', 'fresh')],
        include_metadata=True,
        fresh_start=1,
    )
    assert len(captured_plans) == 1
    joined = '\n'.join(captured_plans[0])
    assert 'MATERIALIZE positions' in joined
    assert 'SEARCH c USING INDEX' in joined
    assert 'SCAN c' not in joined
    assert 'SCAN recommendation_candidates' not in joined

    # Also verify non-metadata playable_source helper stayed untouched.
    assert playable_source_sql('s')
