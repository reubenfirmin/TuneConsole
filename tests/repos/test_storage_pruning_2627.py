"""Focused regression coverage for #2627 database pruning across runtime tables."""
import pytest

from tests.store_fixture_support import _file_consumer_store, bounded_consumer_schema
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.core.recommendation_pools import RankingChange
from yt_playlist.repos import (
    credit_retention,
    individual_rankings,
    metadata_history,
    metadata_runtime,
    vibe_model_queries,
)
from yt_playlist.repos.state_document_files import REDIRECTS

DAY = 86400.0


@pytest.fixture(scope='module')
def _schema():
    with bounded_consumer_schema((('rock', 'Rock'),)) as source:
        yield source


@pytest.fixture
def store(tmp_path, _schema):
    with _file_consumer_store(tmp_path, _schema) as database:
        try:
            yield database
        finally:
            database.retention.close()


def test_2627_prunes_unused_measurements_and_preserves_active_and_model_inputs(store):
    e1 = store.tracks.upsert_track('v1', 'Song One', 'Artist', 'Album', 180)
    e2 = store.tracks.upsert_track('v2', 'Song Two', 'Artist', 'Album', 190)
    r1 = store.tracks.catalog_subject(e1)['recording_id']
    r2 = store.tracks.catalog_subject(e2)['recording_id']

    with atomic_write(store):
        for sid, rid, vid in (('s1', r1, 'v1'), ('s2', r2, 'v2')):
            store.conn.execute(
                'INSERT INTO sample_attributes(id,recording_id,video_id,run_id,point,filename,captured_at,file_status) '
                "VALUES (?,?,?,?,'middle',?,10.0,'ready')",
                (sid, rid, vid, f'run-{sid}', f'{sid}.flac'),
            )
        active_id = store.conn.execute(
            "INSERT INTO measurements(recording_id,vibe,score,support,source,input_digest,measured_at,used_by_model) "
            "VALUES (?,'relax',0.8,1.0,'audio_measurement','d-active',10.0,0)", (r1,),
        ).lastrowid
        store.conn.execute(
            "INSERT INTO recording_vibes(recording_id,vibe,score,support,source,measurement_id) "
            "VALUES (?,'relax',0.8,1.0,'audio_measurement',?)", (r1, active_id),
        )
        superseded_id = store.conn.execute(
            "INSERT INTO measurements(recording_id,vibe,score,support,source,input_digest,measured_at,used_by_model) "
            "VALUES (?,'relax',0.2,1.0,'audio_measurement','d-old',5.0,0)", (r1,),
        ).lastrowid
        model_id = store.conn.execute(
            "INSERT INTO measurements(recording_id,vibe,score,support,source,input_digest,measured_at,used_by_model) "
            "VALUES (?,'relax',0.7,1.0,'provider_measurement','d-model',1.0,1)", (r2,),
        ).lastrowid
        provider_unused_id = store.conn.execute(
            "INSERT INTO measurements(recording_id,vibe,score,support,source,input_digest,measured_at,used_by_model) "
            "VALUES (?,'relax',0.6,1.0,'provider_measurement','d-unused',1.0,0)", (r2,),
        ).lastrowid
        store.conn.executemany(
            'INSERT INTO measurement_samples(measurement_id,sample_id) VALUES (?,?)',
            [(active_id, 's1'), (superseded_id, 's1'), (model_id, 's2'), (provider_unused_id, 's2')],
        )

    with atomic_write(store):
        pruned_m, pruned_s = vibe_model_queries.prune_unused_measurements(store.conn, 100 * DAY)

    assert pruned_m == 2 and pruned_s == 2
    remaining = {row[0] for row in store.conn.execute('SELECT id FROM measurements')}
    assert remaining == {active_id, model_id}
    sample_links = {tuple(row) for row in store.conn.execute(
        'SELECT measurement_id,sample_id FROM measurement_samples').fetchall()}
    assert sample_links == {(active_id, 's1'), (model_id, 's2')}
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()


def test_2627_purges_retired_credit_observations_after_90_days(store):
    entry = store.tracks.upsert_track('v', 'Song', 'Initial', None, 200)
    with atomic_write(store):
        store.artists.observe(entry, 'First', [{'name': 'First', 'id': 'first'}], delivery_key='old-k', now=1.0)
        store.artists.observe(entry, 'Second', [{'name': 'Second', 'id': 'second'}], delivery_key='cur-k', now=2.0)

    old_id = store.conn.execute("SELECT id FROM artist_credit_observations WHERE delivery_key='old-k'").fetchone()[0]
    cur_id = store.conn.execute("SELECT id FROM artist_credit_observations WHERE delivery_key='cur-k'").fetchone()[0]

    with atomic_write(store):
        assert credit_retention.step(store.conn, 40 * DAY)
    assert store.conn.execute('SELECT retired FROM artist_credit_observations WHERE id=?', (old_id,)).fetchone()[0] == 1

    with atomic_write(store):
        assert credit_retention.step(store.conn, 95 * DAY)
    assert store.conn.execute('SELECT 1 FROM artist_credit_observations WHERE id=?', (old_id,)).fetchone() is None
    assert store.conn.execute('SELECT is_selected,is_capture_head FROM artist_credit_observations WHERE id=?', (cur_id,)).fetchone()[:] == (1, 1)


def test_2627_skips_routine_selects_and_prunes_unproven_select_rows(store):
    entry = store.tracks.upsert_track('v1', 'Song', 'Artist', 'Album', 180)
    rid = store.tracks.catalog_subject(entry)['recording_id']

    with atomic_write(store):
        metadata_runtime.select(store.conn, entry, 'genre', 'House', 'lastfm', now=50.0)
    assert store.conn.execute("SELECT count(*) FROM recording_metadata_events WHERE operation='select'").fetchone()[0] == 0

    with atomic_write(store):
        metadata_history.append(store.conn, entry, rid, 'genre', 'lastfm', 'select', 'House', 50.0)
        metadata_history.append(store.conn, entry, rid, 'video_type', 'youtube', 'select', 'MUSIC_VIDEO_TYPE_ATV', 51.0,
                                evidence={'endpoint': 'get_watch_playlist'})
        metadata_history.append(store.conn, entry, rid, 'title', 'user', 'edit', 'Manual Title', 52.0)

    history = store.retention.managed.repository
    assert history.has_prunable_history(60.0)
    with atomic_write(store):
        removed, _cursor = metadata_history.prune_routine_selections(store.conn)

    assert removed == 1
    assert not history.has_prunable_history(60.0)
    rows = [(r[0], r[1]) for r in store.conn.execute(
        'SELECT field,operation FROM recording_metadata_events WHERE recording_id=? ORDER BY id', (rid,))]
    assert rows == [('video_type', 'select'), ('title', 'edit')]
    assert REDIRECTS.read(store.conn, f'metadata-events:{rid}') is not None


def test_2627_caps_vibe_and_ppr_pools_and_prunes_telemetry_and_receipts(store):
    rids = []
    keys = []
    with atomic_write(store):
        for idx in range(individual_rankings.VIBE_POOL_CAP + 20):
            tid = store.tracks.upsert_track(f'vid_{idx}', f'Song {idx}', 'Artist', 'Album', 180, True)
            rid = store.conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (tid,)).fetchone()[0]
            key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?', (rid,)).fetchone()[0]
            rids.append(rid)
            keys.append(key)

        changes = [RankingChange(rid, float(i), 0.5) for i, rid in enumerate(rids)]
        individual_rankings.revise(store.conn, 'vibe:relax', '', 'wheelhouse', changes, 100.0, set(rids))
        store.conn.execute("INSERT INTO taste_groups(external_key,created_at,name,display) VALUES ('live-g',100.0,'Live',1)")
        individual_rankings.replace_group(store.conn, 'live-g', keys[:individual_rankings.PPR_POOL_CAP + 15], 100.0)
        orphan_pool = individual_rankings.ensure(store.conn, 'radio', 'deleted-g', 'ppr')
        store.conn.execute('INSERT INTO recommendation_candidates(pool_id,recording_id,order_key) VALUES (?,?,0.0)',
                           (orphan_pool, rids[0]))

    vibe_pool = store.conn.execute("SELECT eligible_count FROM recommendation_pools WHERE surface='vibe:relax'").fetchone()[0]
    live_ppr = store.conn.execute("SELECT eligible_count FROM recommendation_pools WHERE mode_key='live-g'").fetchone()[0]
    assert vibe_pool == individual_rankings.VIBE_POOL_CAP
    assert live_ppr == individual_rankings.PPR_POOL_CAP

    acc_id = store.accounts.upsert_account('acc', 'Acc', is_master=False)
    now = 100 * DAY
    with atomic_write(store):
        store.conn.execute("INSERT INTO player_events(account_id,kind,video_id,at) VALUES (?,'tick','vid_0',?)",
                           (acc_id, now - 45 * DAY))
        store.conn.execute("INSERT INTO player_events(account_id,kind,video_id,at) VALUES (?,'track_exit','vid_0',?)",
                           (acc_id, now - 45 * DAY))
        store.conn.execute("INSERT INTO player_events(account_id,kind,video_id,at) VALUES (?,'tick','vid_0',?)",
                           (acc_id, now - 5 * DAY))
        store.conn.execute("INSERT INTO playback_feedback_receipts VALUES ('old-r',?,'player',?,1)",
                           (acc_id, now - 45 * DAY))
        store.conn.execute("INSERT INTO playback_feedback_receipts VALUES ('new-r',?,'player',?,1)",
                           (acc_id, now - 5 * DAY))

    result = store.retention.maintain_runtime_history(now)
    assert result['pools_removed'] == 1
    assert result['raw_telemetry'] == 1
    assert result['feedback_receipts'] == 1
    kinds = sorted(r[0] for r in store.conn.execute('SELECT kind FROM player_events'))
    assert kinds == ['tick', 'track_exit']
    receipts = [r[0] for r in store.conn.execute('SELECT capture_id FROM playback_feedback_receipts')]
    assert receipts == ['new-r']
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
