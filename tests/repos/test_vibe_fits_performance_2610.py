"""Verify #2610 served_vibe_fits parity and recording-driven query plans."""
from tests.audio_model_support import save_measured_vibe


def _seed_ab_recording(store, video_id, title, mbid, *, linked_mbid=None, identifier_status='accepted',
                       with_source=True, cruise=0.72, relax=0.31):
    if with_source:
        eid = store.tracks.upsert_track(video_id, title, 'Artist', 'Album', 180)
        rid = store.conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (eid,)).fetchone()[0]
    else:
        rid = store.conn.execute(
            'INSERT INTO recordings(identity_key,title,artist,effective_title,effective_artist) '
            'VALUES (?,?,?,?,?) RETURNING id',
            (f'{title.lower()}|artist', title, 'Artist', title, 'Artist'),
        ).fetchone()[0]
    with store.conn:
        if mbid is not None:
            store.conn.execute(
                'UPDATE recordings SET mb_recording_id=?,effective_mb_recording_id=?,'
                'acousticbrainz_cruise=?,acousticbrainz_relax=? WHERE id=?',
                (mbid, mbid, cruise, relax, rid),
            )
        else:
            store.conn.execute(
                'UPDATE recordings SET acousticbrainz_cruise=?,acousticbrainz_relax=? WHERE id=?',
                (cruise, relax, rid),
            )
        source_mbid = linked_mbid if linked_mbid is not None else mbid
        if source_mbid is not None:
            src_id = store.conn.execute(
                "INSERT INTO rec_musical_sources(provider,scope,entity_id) VALUES ('acousticbrainz','recording',?) "
                "ON CONFLICT(provider,scope,entity_id) DO UPDATE SET entity_id=excluded.entity_id RETURNING id",
                (source_mbid,),
            ).fetchone()[0]
            store.conn.execute(
                'INSERT INTO rec_musical_links(source_id,recording_id,delivery_id,'
                'classifier_danceability,classifier_mood_party,classifier_mood_aggressive,'
                'classifier_mood_happy,classifier_mood_sad,classifier_mood_relaxed,'
                'classifier_mood_acoustic,classifier_instrumental) '
                "VALUES (?,?,'run-2610',0.8,0.5,0.2,0.7,0.1,0.3,0.4,0.2)",
                (src_id, rid),
            )
            store.conn.execute(
                "INSERT INTO recording_identifiers(recording_id,entity_type,scheme,source,value,status) "
                "VALUES (?,'recording','musicbrainz','musicbrainz',?,?)",
                (rid, source_mbid, identifier_status),
            )
    key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?', (rid,)).fetchone()[0]
    return rid, key


def test_readiness_and_overlay_rows_match_served_vibe_fits_view(store):
    # 1. Recording with both qualifying AB estimates and measured vibes (one measured + one support=0 suppression)
    rid_mix, key_mix = _seed_ab_recording(store, 'v2610-mix', 'Mixed Signal', 'MB-MIX-1', linked_mbid='mb-mix-1')
    with store.conn:
        save_measured_vibe(store.conn, rid_mix, 'cruise', 0.91)
        # support=0 on 'relax' must suppress the AcousticBrainz fallback for 'relax' in readiness_rows
        # and still be omitted from overlay_rows (support > 0 only).
        meas_zero = store.conn.execute(
            "INSERT INTO measurements(recording_id,vibe,score,support,source,input_digest) "
            "VALUES (?,'relax',0.4,0.0,'audio_measurement','fixture-zero') RETURNING id",
            (rid_mix,),
        ).fetchone()[0]
        store.conn.execute(
            "INSERT INTO recording_vibes(recording_id,vibe,score,support,source,measurement_id) "
            "VALUES (?,'relax',0.4,0.0,'audio_measurement',?)",
            (rid_mix, meas_zero),
        )
        # Heuristic row must be ignored and allow AcousticBrainz fallback (e.g., if cruise wasn't measured; here test uplift via AB column).
        store.conn.execute(
            "UPDATE recordings SET acousticbrainz_uplift=0.66 WHERE id=?",
            (rid_mix,),
        )
        store.conn.execute(
            "INSERT INTO recording_vibes(recording_id,vibe,score,support,source) "
            "VALUES (?,'uplift',0.2,1.0,'heuristic')",
            (rid_mix,),
        )

    # 2. Recording with valid AB estimates only (no recording_vibes rows)
    _rid_ab, key_ab = _seed_ab_recording(store, 'v2610-ab', 'AB Only', 'MB-AB-2')

    # 3. Recording with conflicting identifier (must NOT emit AB estimates)
    _rid_conflict, key_conflict = _seed_ab_recording(
        store, 'v2610-conf', 'Conflict Track', 'MB-CONF-3', identifier_status='conflicting'
    )

    # 4. Recording with mismatched effective_mb_recording_id (must NOT emit AB estimates)
    _rid_mismatch, key_mismatch = _seed_ab_recording(
        store, 'v2610-mis', 'Mismatch Track', 'MB-REAL-4', linked_mbid='MB-OTHER-4'
    )

    # 5. Recording without track_sources (must NOT emit AB estimates)
    _rid_nosrc, key_nosrc = _seed_ab_recording(
        store, 'v2610-nosrc', 'No Source Track', 'MB-NOSRC-5', with_source=False
    )

    keys = [key_mix, key_ab, key_conflict, key_mismatch, key_nosrc]
    qs = ','.join('?' for _ in keys)
    expected_readiness = [
        tuple(row) for row in store.conn.execute(
            'SELECT r.identity_key,r.musical_profile_version,r.musical_profile_digest,'
            'v.vibe,v.score,v.support,v.source FROM recordings r '
            'LEFT JOIN served_vibe_fits v ON v.recording_id=r.id '
            f'WHERE r.identity_key IN ({qs}) ORDER BY r.identity_key,v.vibe',
            keys,
        ).fetchall()
    ]
    actual_readiness = store.musical_profiles.repository.readiness_rows(keys)
    assert actual_readiness == expected_readiness

    expected_overlay = sorted(
        (
            (row['identity_key'], {k: row[k] for k in (
                'recording_id', 'vibe', 'score', 'support', 'source', 'recordings', 'variance', 'prediction_id'
            )})
            for row in store.conn.execute(
                'SELECT r.identity_key,v.recording_id,v.vibe,v.score,v.support,v.source,'
                'v.recordings,v.variance,v.prediction_id '
                'FROM served_vibe_fits v JOIN recordings r ON r.id=v.recording_id '
                f'WHERE r.identity_key IN ({qs}) AND v.support>0',
                keys,
            ).fetchall()
        ),
        key=lambda item: (item[0], item[1]['vibe']),
    )
    actual_overlay = sorted(
        store.vibe_predictions.repository.overlay_rows(keys),
        key=lambda item: (item[0], item[1]['vibe']),
    )
    assert actual_overlay == expected_overlay


def test_served_fits_for_recordings_uses_recording_driven_plan(store):
    rid, key = _seed_ab_recording(store, 'v2610-plan', 'Plan Song', 'MB-PLAN-1')
    plans = []
    with store.read_view(pinned=True) as reader:
        orig_execute = reader.conn.execute

        def trace_execute(sql, params=()):
            if 'ix_musical_links_acousticbrainz_classifiers' in sql:
                plans.extend(row[-1] for row in orig_execute('EXPLAIN QUERY PLAN ' + sql, params).fetchall())
            return orig_execute(sql, params)

        reader.conn.execute = trace_execute
        try:
            rows = reader.vibe_predictions.repository.overlay_rows([key])
        finally:
            reader.conn.execute = orig_execute

    assert any(r['vibe'] == 'cruise' and r['recording_id'] == rid for _, r in rows)
    assert any('ix_recording_acousticbrainz_estimates' in line for line in plans), plans
    assert any('ix_musical_links_acousticbrainz_classifiers' in line for line in plans), plans
    assert not any('SCAN' in line for line in plans), plans


def test_served_fits_skip_acousticbrainz_fallback_when_all_vibes_present(store):
    rid, key = _seed_ab_recording(store, 'v2610-full', 'All Measured', 'MB-FULL-1')
    with store.conn:
        for vibe in ('cruise', 'release', 'uplift', 'energize', 'concentrate'):
            save_measured_vibe(store.conn, rid, vibe, 0.8)
        # support=0 on 'relax' still counts as covering 'relax' so AB fallback must stay suppressed.
        meas_zero = store.conn.execute(
            "INSERT INTO measurements(recording_id,vibe,score,support,source,input_digest) "
            "VALUES (?,'relax',0.3,0.0,'audio_measurement','fixture-zero-full') RETURNING id",
            (rid,),
        ).fetchone()[0]
        store.conn.execute(
            "INSERT INTO recording_vibes(recording_id,vibe,score,support,source,measurement_id) "
            "VALUES (?,'relax',0.3,0.0,'audio_measurement',?)",
            (rid, meas_zero),
        )

    fallback_queries = []
    with store.read_view(pinned=True) as reader:
        orig_execute = reader.conn.execute

        def trace_execute(sql, params=()):
            if 'ix_recording_acousticbrainz_estimates' in sql or 'ix_musical_links_acousticbrainz_classifiers' in sql:
                fallback_queries.append(sql)
            return orig_execute(sql, params)

        reader.conn.execute = trace_execute
        try:
            readiness = reader.musical_profiles.repository.readiness_rows([key])
            overlay = reader.vibe_predictions.repository.overlay_rows([key])
        finally:
            reader.conn.execute = orig_execute

    assert fallback_queries == []
    assert any(row[3] == 'relax' and row[5] == 0.0 for row in readiness)
    assert all(row['vibe'] != 'relax' for _, row in overlay)
