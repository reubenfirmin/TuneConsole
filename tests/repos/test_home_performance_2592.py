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


def test_single_album_notes_read_skips_unrelated_albums(file_backed_store, monkeypatch):
    from yt_playlist.rec import album_notes
    from yt_playlist.repos import album_note_outputs
    from yt_playlist.repos.state_document_files import Owner

    store = file_backed_store
    for index in range(6):
        store.album_notes.publish(
            f'ALB-{index}',
            {
                'editorial_version': 7,
                'retry_at': 9999999999,
                'rating': {'score': '8.5', 'url': 'https://pitchfork.com/reviews/albums/test/'},
            },
            100.0 + index,
        )

    read_names = []
    orig_read = Owner.read

    def spy_read(self, conn, name):
        read_names.append(name)
        return orig_read(self, conn, name)

    monkeypatch.setattr(Owner, 'read', spy_read)
    note = album_notes.read(store, {'browse_id': 'ALB-2', 'artist': 'Artist', 'title': 'Album 2'})
    assert note['rating']['score'] == '8.5'
    assert read_names == ['note:ALB-2']

    read_names.clear()
    needed = store.album_notes.capture_request(
        SimpleNamespace(record=lambda *a, **kw: None),
        [
            {'browse_id': 'ALB-1', 'artist': 'Artist', 'title': 'Album 1'},
            {'browse_id': 'ALB-NEW', 'artist': 'Artist', 'title': 'Album New'},
        ],
        200.0,
    )
    assert needed == {'ALB-NEW'}
    assert read_names == ['note:ALB-1']
    assert set(album_note_outputs.read_many(store.conn, ['ALB-0', 'ALB-3', 'ALB-MISSING'])) == {'ALB-0', 'ALB-3'}


def test_receipt_caches_invalidate_when_file_receipts_advance(file_backed_store):
    from yt_playlist.rec import choice_bandit, group_learning

    store = file_backed_store
    # 1. Listener permanent weights receipt invalidation
    store.rec_proposals.put_proposals('listener_permanent_v2', {'weights': {'genre:house': 0.8}}, 10.0)
    first_weights = store.rec_model.get_weights(now=10.0)
    assert first_weights['genre:house'] == 0.8

    store.rec_proposals.put_proposals('listener_permanent_v2', {'weights': {'genre:house': 0.25}}, 20.0)
    store._memoized_reads = None
    second_weights = store.rec_model.get_weights(now=20.0)
    assert second_weights['genre:house'] == 0.25

    # 2. Compiled group_learning estimates receipt invalidation
    params = choice_bandit.parameters(store)
    preview = {'groups': [{'group_id': 'g1', 'name': 'House', 'genres': [('House', 1)]}]}
    obs_one = {
        'opportunity': 'opp-1',
        'positive': 1.0,
        'negative': 0.0,
        'selected': True,
        'day': 1,
        'offer_at': 10.0,
        'expires_at': 1000.0,
        'option': {'id': 'opt-1', 'label': 'House', 'genres': ['House'], 'group_id': 'g1'},
    }
    store.rec_proposals.put_proposals(
        'group_choice_bandit',
        {'schema': 1, 'policy': group_learning.POLICY, 'parameters': params, 'at': 10.0,
         'themes': [obs_one], 'excluded': {}, 'state_version': 'v1'},
        10.0,
    )
    first_state = group_learning.current_state(store, preview, 20.0, estimates_only=True)
    assert first_state['rows'][0]['estimate'] > 0.5

    obs_two = {**obs_one, 'opportunity': 'opp-2', 'positive': 0.0, 'negative': 5.0, 'selected': False}
    store.rec_proposals.put_proposals(
        'group_choice_bandit',
        {'schema': 1, 'policy': group_learning.POLICY, 'parameters': params, 'at': 20.0,
         'themes': [obs_two], 'excluded': {}, 'state_version': 'v2'},
        20.0,
    )
    second_state = group_learning.current_state(store, preview, 30.0, estimates_only=True)
    assert second_state['rows'][0]['estimate'] < 0.5


def test_revisit_hydrates_only_selected_playlists_and_batches_credits(store, monkeypatch):
    from yt_playlist.rec import home_prepared

    account = store.accounts.upsert_account('Main', None, True)
    playlist_ids = []
    for index in range(5):
        eid = store.tracks.upsert_track(f'rv-{index}', f'Song {index}', f'Artist {index}', 'Album', 180)
        pid = store.playlists.upsert_playlist(account, f'PL-RV-{index}', f'Revisit {index}', 1, f'h-{index}', 100)
        store.playlists.set_playlist_tracks(pid, [eid])
        playlist_ids.append(pid)

    store.rec_proposals.put_proposals(
        'home_revisit',
        {
            'rediscover': [{'id': pid, 'last_played': '2 months ago'} for pid in playlist_ids],
            'rediscover_albums': [],
            'rediscover_tracks': [],
        },
        1000.0,
    )

    preview_calls = []
    orig_preview = store.playlists.home_preview
    monkeypatch.setattr(
        store.playlists,
        'home_preview',
        lambda pid: (preview_calls.append(pid), orig_preview(pid))[1],
    )
    credit_calls = []
    orig_credits = store.artists.video_credits_many
    monkeypatch.setattr(
        store.artists,
        'video_credits_many',
        lambda videos: (credit_calls.append(list(videos)), orig_credits(videos))[1],
    )

    result = home_prepared.revisit(store, 2000.0)
    assert len(result['rediscover']) == 2
    assert len(preview_calls) == 2
    assert len(credit_calls) == 1
    assert all('artist_credits' in tr for pl in result['rediscover'] for tr in pl['tracks'])


def test_comfort_facts_parity_and_library_scope(store):
    from yt_playlist.library import ratings

    account = store.accounts.upsert_account('Main', None, True)
    with store.conn:
        listening.calendar(store.conn, account, 'UTC')

    entry_id = store.tracks.upsert_track('cf_lib', 'Comfort Song', 'Artist', 'Album', 180)
    lib_key = store.tracks.catalog_subject(entry_id)['identity_key']
    # Non-library observed song (e.g. discovery / scored outside library) must be excluded.
    non_lib_key = store.tracks.observe_track('cf_outside', 'Outside Song', 'Other', album='Outside', duration_s=180)
    with store.conn:
        store.conn.execute(
            "UPDATE recordings SET discovery_entry_id=1 WHERE identity_key=?",
            (non_lib_key,),
        )

    day1, day2 = 86400, 2 * 86400
    # day1: 2 exact plays (>1h apart so distinct events) plus a calendar observation on the same day (must not double-count day1)
    # day2: calendar-only fallback observation (contributes 1 play)
    store.history.record_play_event(account, lib_key, 'cf_lib', day1 + 10, source_timezone='UTC', context_choice=False)
    store.history.record_play_event(account, lib_key, 'cf_lib', day1 + 5000, source_timezone='UTC', context_choice=True)
    with store.conn:
        listening.observe_day(store.conn, account, lib_key, listening.day_at(day1, 'UTC'), 'independent', 'UTC', day1 + 30)
        listening.observe_day(store.conn, account, lib_key, listening.day_at(day2, 'UTC'), 'independent', 'UTC', day2 + 40)
    ratings.record_observations(store, account, {'cf_lib': 'LIKE'}, source='sync', now=day1 + 60)

    facts = store.rec_candidates.comfort_facts([lib_key, non_lib_key])
    assert len(facts) == 1
    assert facts[0]['key'] == lib_key
    assert facts[0]['liked'] == 1
    assert facts[0]['plays'] == 3
    assert facts[0]['last_played'] == float(day2 + 12 * 3600 + 86400)


def test_mix_candidates_local_sources_uses_partial_local_index(store):
    with store.conn:
        rec_id = store.conn.execute(
            "INSERT INTO recordings(identity_key,title,artist,effective_title,effective_artist,has_saved_source) "
            "VALUES ('local mix|artist','Local Mix','Artist','Local Mix','Artist',1) RETURNING id"
        ).fetchone()[0]
        store.conn.execute(
            "INSERT INTO track_sources(recording_id,video_id,title,artist,"
            "source_type,local_id,local_root,local_path,local_present,available,library_origin) "
            "VALUES (?,NULL,'Local Mix','Artist','local','loc-2592-mix','/music',"
            "'mix.mp3',1,1,'local_music')",
            (rec_id,),
        )
        pool_id = store.conn.execute(
            "INSERT INTO recommendation_pools(surface,mode_key,pool_key,purpose,eligible_count) "
            "VALUES ('home','all','wheelhouse','card',1) RETURNING id"
        ).fetchone()[0]
        store.conn.execute(
            "INSERT INTO recommendation_candidates(pool_id,recording_id,order_key,score,evaluated_at) "
            "VALUES (?,?,0,1.0,100.0)",
            (pool_id, rec_id),
        )

    plans = []
    with store.read_view(pinned=True) as reader:
        original_execute = reader.conn.execute

        def trace_execute(sql, params=()):
            if 'local_sources AS MATERIALIZED' in sql:
                plans.extend(row[-1] for row in original_execute('EXPLAIN QUERY PLAN ' + sql, params).fetchall())
            return original_execute(sql, params)

        reader.conn.execute = trace_execute
        try:
            slots = (('home', 'all', 'wheelhouse'),)
            ranks_by_slot, facts = reader.recommendations.repository.complete_rank_rows(slots, include_metadata=True)
        finally:
            reader.conn.execute = original_execute

    assert rec_id in facts
    assert any('ix_track_source_local_id' in line for line in plans), plans
    assert not any('SCAN s USING INDEX ix_entries_recording' in line for line in plans), plans


def test_version_policy_epoch_cache_reuses_and_invalidates(file_backed_store, monkeypatch):
    from yt_playlist.repos.tracks import TrackRepo
    from yt_playlist.util.version_policy import VersionSelection

    store = file_backed_store
    keys = []
    for video in ('orig-cache', 'remix-cache'):
        source = store.tracks.upsert_track(video, video, 'Artist', available=True)
        keys.append(store.tracks.catalog_subject(source)['identity_key'])
    store.tracks.edit_recording_relationships('remix-cache', 'link', kind='remix_of',
                                              other_video='orig-cache', now=20)

    loads = []
    orig_load = TrackRepo._load_version_policy

    def counted_load(self):
        loads.append(True)
        return orig_load(self)

    monkeypatch.setattr(TrackRepo, '_load_version_policy', counted_load)

    with store.read_view(pinned=True) as reader:
        first = reader.tracks.version_policy(destination=[keys[0]])
    assert not VersionSelection(first).permits(keys[1])
    first['confirmed_memberships'].clear()
    with store.read_view(pinned=True) as reader:
        second = reader.tracks.version_policy(destination=[keys[0]])
    assert not VersionSelection(second).permits(keys[1])
    assert len(loads) == 1

    group = next(row for row in store.tracks.recording_relationships('remix-cache')['relationships']
                 if row['kind'] == 'version_group')
    store.tracks.edit_recording_relationships('remix-cache', 'split', relationship=group['id'], now=21)
    with store.read_view(pinned=True) as reader:
        split = reader.tracks.version_policy(destination=[keys[0]])
    assert split['membership_revision'] != second['membership_revision']
    assert VersionSelection(split).permits(keys[1])
    assert len(loads) == 2


def test_complete_rank_rows_per_pool_limit_and_chunked_additional_artists(file_backed_store):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from yt_playlist.rec import home_cards
    from yt_playlist.controllers.recommendation_publications import RecommendationPublications

    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    pid = store.playlists.upsert_playlist(account, 'PL-2660', 'Owned', 0, 'h', 0)
    e1 = store.tracks.upsert_track('v-2660-1', 'Song One', 'Artist One', 'Album 1', 180)
    e2 = store.tracks.upsert_track('v-2660-2', 'Song Two', 'Artist Two', 'Album 2', 190)
    store.playlists.set_playlist_tracks(pid, [e1, e2])
    r1 = store.tracks.catalog_subject(e1)['recording_id']
    r2 = store.tracks.catalog_subject(e2)['recording_id']
    with store.conn:
        pool_id = store.conn.execute(
            "INSERT INTO recommendation_pools(surface,mode_key,pool_key,purpose,eligible_count) "
            "VALUES ('home','all','wheelhouse','card',2) RETURNING id"
        ).fetchone()[0]
        store.conn.executemany(
            'INSERT INTO recommendation_candidates(pool_id,recording_id,order_key,score,evaluated_at) VALUES (?,?,?,?,?)',
            [(pool_id, r1, 0.0, 0.9, 100.0), (pool_id, r2, 1.0, 0.8, 100.0)],
        )

    queries = []
    with store.read_view(pinned=True) as reader:
        original_execute = reader.conn.execute

        def trace_execute(sql, params=()):
            if 'recording_additional_artists' in sql:
                queries.append((sql, tuple(params)))
            return original_execute(sql, params)

        reader.conn.execute = trace_execute
        try:
            ranks_by_slot, facts = reader.recommendations.complete_ranks(
                (('home', 'all', 'wheelhouse'),),
                include_metadata=True,
                per_pool_limit=1,
            )
        finally:
            reader.conn.execute = original_execute

    assert len(ranks_by_slot[0]) == 1
    assert set(facts) == {r1}
    assert ranks_by_slot[0][0][2:] == (0, 0.9, r1)
    assert len(queries) == 1
    assert 'WHERE recording_id IN (?)' in queries[0][0]
    assert queries[0][1] == (r1,)

    # Verify Mix Tapes batch cache shares across ephemeral HomeCards.live instances and invalidates on write.
    loads = []
    orig_mix = RecommendationPublications.mix_candidates

    def counted_mix(self, *args, **kwargs):
        loads.append(True)
        return orig_mix(self, *args, **kwargs)

    class NullJobs:
        def latest(self, kind, parameters):
            return None

    home_cards._MIX_BATCH_CACHE.clear()
    summary = {'breadth': {'families': {}}, 'eras': {}, 'genre_options': []}
    orig_attr = RecommendationPublications.mix_candidates
    RecommendationPublications.mix_candidates = counted_mix
    try:
        for _ in range(2):
            with store.read_view(pinned=True) as reader:
                cards = home_cards.HomeCards.live(reader, NullJobs(), SimpleNamespace(warning=lambda *a, **k: None), summary)
                batch_key = (reader.recommendations.catalog_read_version(), reader.db_epoch())
                if (cached := home_cards._get_cached_mix_batch(store, batch_key)) is None:
                    loaded_batch = cards._load_mix_batch(100.0, None)
                    home_cards._set_cached_mix_batch(store, batch_key, loaded_batch, ())
                else:
                    rebound = cached[0].candidates.rebind(reader.recommendations.repository)
                    assert rebound.repository is reader.recommendations.repository
        assert len(loads) == 1
        store.settings.set_setting('cache_bump_2660', '1')
        with store.read_view(pinned=True) as reader:
            cards = home_cards.HomeCards.live(reader, NullJobs(), SimpleNamespace(warning=lambda *a, **k: None), summary)
            next_key = (reader.recommendations.catalog_read_version(), reader.db_epoch())
            if home_cards._get_cached_mix_batch(store, next_key) is None:
                cards._load_mix_batch(101.0, None)
        assert len(loads) == 2
    finally:
        RecommendationPublications.mix_candidates = orig_attr
        home_cards._MIX_BATCH_CACHE.clear()
