"""Verify #2385/#2361 listening summary & activity view parity and indexed query plans."""
from yt_playlist.core.migrations import optimize_schema_views
from yt_playlist.repos import artist_catalog as artists
from yt_playlist.repos import listening_writes as listening


def _seed_complex_listening(store):
    first = store.accounts.upsert_account('First', None, True)
    second = store.accounts.upsert_account('Second', None, False)
    # Mix canonical collaborations, artist redirects, multi-recording ties,
    # generated ytm_history suppression, independent rescue, legacy_unknown,
    # local null-account plays, and unresolved evidence.
    with store.conn:
        listening.calendar(store.conn, first, 'UTC')
        listening.calendar(store.conn, second, 'UTC')
    e1 = store.tracks.upsert_track('vid1', 'Track One', 'Alpha', None, 180)
    e2 = store.tracks.upsert_track('vid2', 'Track Two', 'Alpha', None, 200)
    e3 = store.tracks.upsert_track('vid3', 'Track Three', 'Beta', None, 220)
    with store.conn:
        r_local = store.conn.execute(
            "INSERT INTO recordings(identity_key,effective_title,effective_artist) "
            "VALUES ('local song|gamma','Local Song','Gamma') RETURNING id"
        ).fetchone()[0]
        local_e = store.conn.execute(
            "INSERT INTO track_sources(recording_id,video_id,source_ref,title,artist,"
            "source_type,local_id,local_root,local_path,local_present,available) "
            "VALUES (?,NULL,NULL,'Local Song','Gamma','local','loc-1','/music','local.mp3',1,1) "
            "RETURNING id",
            (r_local,),
        ).fetchone()[0]
        canon_a = artists.ensure(store.conn, 'Alpha')
        dup_a = artists.ensure(store.conn, 'Alpha Old', provider='youtube', provider_id='DUP_A')
        store.conn.execute(
            'UPDATE artists SET redirect_artist_id=?, redirect_created_at=1.0 WHERE id=?',
            (canon_a, dup_a),
        )
        store.conn.execute('DELETE FROM entry_artists WHERE entry_id=?', (e2,))
        store.conn.execute(
            "INSERT INTO entry_artists VALUES (?,0,?,'Alpha Old','controlled')",
            (e2, dup_a),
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
    r_local, k_local = _info(local_e)

    # Same played_at tie across r1 and r2 for canon_a.
    store.history.import_play_events(first, [(k1, 'vid1', 1609459200.0)], source='live')
    store.history.import_play_events(first, [(k2, 'vid2', 1609459200.0)], source='takeout')

    # Second account: generated play suppresses ytm_history on 2021-01-03 unless independent exists.
    store.history.import_play_events(second, [(k1, 'vid1', 1609632000.0), (k3, 'vid3', 1609632000.0)], source='live')
    with store.conn:
        store.conn.execute(
            'UPDATE play_events SET is_generated=1 WHERE account_id=? AND played_at=?',
            (second, 1609632000.0),
        )
        listening.observe_day(store.conn, second, k1, '2021-01-03', 'ytm_history', 'UTC', 100)
        listening.observe_day(store.conn, second, k3, '2021-01-03', 'ytm_history', 'UTC', 100)
        listening.observe_day(store.conn, second, k3, '2021-01-03', 'independent', 'UTC', 100)
        # Legacy unknown observation on earlier day + calendar_day observation on later day.
        store.conn.execute(
            "INSERT INTO listening_observations(account_id,raw_identity_key,recording_id,"
            "unresolved_subject_key,source_day,day,source,timezone,precision,"
            "first_observed_at,last_observed_at,capture_id,capture_item_id) "
            "VALUES (?,NULL,?,NULL,NULL,'2019-05-01','takeout',NULL,'legacy_unknown',10,10,99,99)",
            (second, r2),
        )
        # Account-NULL local play event with play_event_sources.
        cur = store.conn.execute(
            "INSERT INTO play_events(account_id,raw_identity_key,recording_id,unresolved_subject_key,"
            "video_id,played_at,playlist_ytm_id,membership_ref_id,like_status,is_generated,day,"
            "local_entry_id,local_capture_id,local_recording_reference,local_timezone,audible_s) "
            "VALUES (NULL,?,?,NULL,NULL,1609804800.0,NULL,NULL,NULL,0,'2021-01-05',?,?,?,'UTC',120.0)",
            (k_local, r_local, local_e, '1' * 36, '2' * 36),
        )
        store.conn.execute("INSERT INTO play_event_sources(event_id,source) VALUES (?,'local')", (cur.lastrowid,))

    # Unresolved play_events & unresolved observations (generated + independent + rescued).
    store.history.import_play_events(first, [('unres|track', 'unres-vid', 1609891200.0)], source='live')
    store.history.import_play_events(first, [('unres|suppressed', 'unres-vid2', 1580688000.0)], source='live')
    with store.conn:
        store.conn.execute(
            "UPDATE play_events SET is_generated=1 WHERE account_id=? AND unresolved_subject_key='unres|suppressed'",
            (first,),
        )
        listening.observe_day(store.conn, second, 'unres|obs', '2020-02-02', 'ytm_history', 'UTC', 100)
        listening.observe_day(store.conn, first, 'unres|suppressed', '2020-02-03', 'ytm_history', 'UTC', 100)

    return dict(first=first, second=second, r1=r1, r2=r2, r3=r3, r_local=r_local,
                canon_a=canon_a, dup_a=dup_a)


def _fetch_all_views(conn):
    return {
        'recording_listening_summary': [
            tuple(r) for r in conn.execute(
                'SELECT * FROM recording_listening_summary ORDER BY account_id, recording_id'
            )
        ],
        'artist_listening_summary': [
            tuple(r) for r in conn.execute(
                'SELECT * FROM artist_listening_summary ORDER BY account_id, artist_id'
            )
        ],
        'listening_activity': [
            tuple(r) for r in conn.execute(
                'SELECT * FROM listening_activity ORDER BY account_id, identity_key, day, precision, event_id'
            )
        ],
        'trend_first_play': [
            tuple(r) for r in conn.execute(
                'SELECT * FROM trend_first_play ORDER BY kind, id_key, source'
            )
        ],
    }


def test_2385_views_match_legacy_definitions_across_all_edge_cases(store):
    ids = _seed_complex_listening(store)
    new_outputs = _fetch_all_views(store.conn)

    # Sanity check edge cases represented in fixture data.
    assert any(row[0] is None and row[1] == ids['r_local'] for row in new_outputs['recording_listening_summary'])
    assert any(row[5] == '2019-05-01' for row in new_outputs['recording_listening_summary'])
    assert not any(row[1] == 'unres|suppressed' for row in new_outputs['trend_first_play'])

    track_map = store.trends.first_play_map('track')
    artist_map = store.trends.first_play_map('artist')
    assert track_map == {
        row[1]: row[2] for row in new_outputs['trend_first_play'] if row[0] == 'track'
    }
    assert artist_map == {
        row[1]: row[2] for row in new_outputs['trend_first_play'] if row[0] == 'artist'
    }

    # Verify optimize_schema_views.validate stays happy (no row_number/materialized regressions).
    optimize_schema_views.validate(store.conn)

    # Compare bit-for-bit against pre-C380 view definitions.
    for name in ('trend_first_play', 'artist_listening_summary', 'recording_listening_summary', 'listening_activity'):
        store.conn.execute(f'DROP VIEW "{name}"')
    for name in ('listening_activity', 'recording_listening_summary', 'artist_listening_summary', 'trend_first_play'):
        store.conn.execute(optimize_schema_views.VIEWS[name])

    legacy_outputs = _fetch_all_views(store.conn)
    assert new_outputs == legacy_outputs


def _plan_lines(conn, sql, params=()):
    return [row[-1] for row in conn.execute('EXPLAIN QUERY PLAN ' + sql, params)]


def test_2385_and_2361_query_plans_eliminate_full_table_scans(store):
    ids = _seed_complex_listening(store)

    rls_plan = _plan_lines(store.conn, 'SELECT * FROM recording_listening_summary WHERE recording_id = ?', (ids['r1'],))
    assert not any(line.startswith('SCAN p ') or line.startswith('SCAN o ') for line in rls_plan), rls_plan
    assert any('recording_id=?' in line for line in rls_plan), rls_plan

    als_plan = _plan_lines(store.conn, 'SELECT * FROM artist_listening_summary WHERE artist_id = ?', (ids['canon_a'],))
    assert not any(
        line.startswith(('SCAN p ', 'SCAN o ', 'SCAN ea ', 'SCAN ar ', 'SCAN ts '))
        for line in als_plan
    ), als_plan
    assert any('ix_entry_artist_subject' in line and 'artist_id=?' in line for line in als_plan), als_plan

    act_plan = _plan_lines(store.conn, 'SELECT * FROM listening_activity')
    assert not any('eligible_listening_evidence' in line for line in act_plan), act_plan
    branch2 = act_plan[act_plan.index('UNION ALL') + 1:]
    assert not any(line.startswith('SCAN p') for line in branch2), act_plan

    from yt_playlist.core.migrations.optimize_listening_and_playback_queries import (
        ARTIST_FIRST_PLAY_BRANCH_SQL,
        TRACK_FIRST_PLAY_BRANCH_SQL,
    )
    track_plan = _plan_lines(store.conn, TRACK_FIRST_PLAY_BRANCH_SQL)
    assert any('ix_play_event_recording_time' in line and 'recording_id=?' in line for line in track_plan), track_plan

    artist_plan = _plan_lines(store.conn, ARTIST_FIRST_PLAY_BRANCH_SQL)
    assert not any('listening_observations' in line and line.startswith('SCAN o') for line in artist_plan), artist_plan

    fb_plan = _plan_lines(
        store.conn,
        "SELECT item_key, MAX(created_at) AS at FROM rec_feedback INDEXED BY ix_rec_feedback_like_action "
        "WHERE kind='like' AND reason='action' AND created_at IS NOT NULL "
        "GROUP BY item_key ORDER BY at DESC, item_key LIMIT 50",
    )
    assert any('ix_rec_feedback_like_action' in line for line in fb_plan), fb_plan
