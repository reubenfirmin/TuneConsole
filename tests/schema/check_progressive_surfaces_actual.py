"""Exercise partially updated rankings on the managed installed library."""
from contextlib import closing
import time
import resource

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.composition.store import Store
from yt_playlist.composition.vibe_readiness_pass import ReadinessPass
from yt_playlist.rec import group_ranking, home_vibe, recording_ranking, vibe_pools, vibe_readiness
from yt_playlist.rec.stored_radio import PreparedRadio


def test_progressive_surfaces():
    path = managed_database()
    if not path:
        pytest.skip('Use the actual library manager')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        start = time.monotonic()
        now = time.time()
        repo = store.recommendations.repository
        recording_ranking.run_batch(store, now)
        assert store.recommendations.candidate_page('home', 'all', 'explore', limit=12)['tracks']
        print('First usable Home after a turn', time.monotonic()-start, flush=True)
        added = time.monotonic()
        video = 'tc-first-import'
        store.tracks.upsert_track(video, 'New song 2549', 'Verification', '', 180)
        key = store.tracks.identity_key_for_video(video)
        # The old metadata backlog must not delay this recording's first score.
        tick = time.time()
        recording_ranking.run_batch(store, tick)
        turns = 2
        updated = store.conn.execute('''SELECT count(DISTINCT recording_id) FROM recommendation_candidates
                                        WHERE evaluated_at=?''', (tick,)).fetchone()[0]
        assert store.recommendations.ranks('home', 'all', 'explore', [key])
        assert 0 < updated <= 64
        print('New song available after', time.monotonic()-added, 'seconds, songs touched', updated,
              'turns since import', turns - 1, flush=True)
        while repo.sweep_underway():
            recording_ranking.run_batch(store, time.time())
            turns += 1
            if turns % 100 == 0:
                print('Sweep turns', turns, 'elapsed', time.monotonic()-start, flush=True)
        print('Full sweep turns, seconds, peak process MiB', turns, time.monotonic()-start,
              resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, flush=True)
        with closing(PreparedRadio(store, now)) as session:
            groups = group_ranking.GroupPass()
            readiness = ReadinessPass()
            for turn, preset in enumerate(home_vibe.PRESETS):
                start = time.monotonic()
                recording_ranking.run_batch(store, now + turn)
                batch = time.monotonic()
                if turn < 2:
                    groups.run(store, now + turn)
                group = time.monotonic()
                readiness.run(store, now + turn)
                print(preset, 'seconds for songs, group, readiness', batch-start, group-batch, time.monotonic()-group)
                assert store.recommendations.page('home', 'all', 'explore', limit=12)
                assert vibe_pools.candidates(store, preset, 'explore')
                with session.planning_read():
                    assert session.tracks('radio', None, 'membership', allowed=lambda track: True)
            assert store.recommendations.repository.vibe_index()
            assert vibe_readiness.load(store, (), ())
            assert store.recommendations.selections('radio', 'ppr')
            print(store.recommendations.repository.ranking_counts())
