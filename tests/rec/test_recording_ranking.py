from contextlib import closing
import logging
from types import SimpleNamespace

import pytest

from yt_playlist.composition.store import Store
from yt_playlist.core import personal_score_cache
from yt_playlist.library.personal_scores import PersonalScores
from yt_playlist.rec import recording_ranking, stored_home
from yt_playlist.rec.progressive import Preparation
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.repos import content_work
from yt_playlist.repos.state_document_files import WORKERS


def add_song(store, n):
    video = 'rank-video-' + str(n)
    store.tracks.upsert_track(video, 'Song ' + str(n), 'Artist', '', 180)
    return store.tracks.identity_key_for_video(video)


def ranked(store, lane):
    return [r['key'] for r in store.recommendations.page('home', 'all', lane, limit=128)]


def test_first_import_and_discovery(file_backed_store):
    store = file_backed_store
    assert not recording_ranking.run_batch(store, 1000)
    key = add_song(store, 1)
    guest = store.discovery.upsert_discovered_track('guest|guest', 'guest', 'Guest', 'Guest', '', None,
                                                    'Techno', None, None, 1001)
    store.tracks.set_track_genre(store.tracks.track_ids_for_videos(['guest'])['guest'], 'Techno')
    recording_ranking.run_batch(store, 1002)
    assert ranked(store, 'wheelhouse') == ranked(store, 'explore') == [key]
    assert not ranked(store, 'comfort')
    assert ranked(store, 'fresh') == [guest]
    assert [r['key'] for r in store.recommendations.page('fresh', 'all', 'fresh')] == [guest]


def test_sweep_continues_during_import_after_restart(file_backed_store):
    store = file_backed_store
    old = [add_song(store, i) for i in range(4)]
    assert recording_ranking.run_batch(store, 1000, limit=2)
    assert set(ranked(store, 'explore')) == set(old[2:])
    reopened = Store(store._db_path)
    with closing(reopened.conn):
        reopened.init_schema()
        for n in range(2):
            key = add_song(reopened, 10 + n)
            content = reopened.prepared_content
            pending = [row for row in content.pending() if row[0] == key]
            content.publish_capture(content.capture(pending), 1001 + n)
            assert recording_ranking.run_batch(reopened, 1001 + n, limit=2)
            assert key in ranked(reopened, 'explore')
        assert set(old) <= set(ranked(reopened, 'explore'))


def test_import_does_not_wait_for_metadata_backlog(file_backed_store):
    store = file_backed_store
    old = [add_song(store, i) for i in range(40)]
    assert recording_ranking.run_batch(store, 1000, limit=4)
    for i in range(3):
        key = add_song(store, 100 + i)
        assert key not in dict(store.prepared_content.pending())
        assert recording_ranking.run_batch(store, 1001 + i, limit=4)
        assert key in ranked(store, 'explore')
        assert set(old[-(7 + i * 3):]) <= set(ranked(store, 'explore'))


def test_scheduled_worker_skips_unavailable_and_slows_when_caught_up(file_backed_store):
    store = file_backed_store
    keys = [add_song(store, i) for i in range(3)]
    with store.conn:
        store.conn.execute("UPDATE track_sources SET available=0,effective_available=0 WHERE video_id='rank-video-2'")
    content = store.prepared_content
    content.publish_capture(content.capture(content.pending()), 1000)
    worker = RecWorker(SimpleNamespace(store=store, now_fn=lambda: 1001, logger=logging.getLogger('test')))
    assert worker._rank_recordings().after == 2
    assert set(ranked(store, 'explore')) == set(keys[:2])
    assert worker._rank_recordings().after == 60
    # A later sweep can span multiple turns without resuming the initial pace.
    assert not recording_ranking.run_batch(store, 1002, limit=2, catch_up=False)
    assert WORKERS.read(store.conn, 'recording_rank_progress')[1] != 0
    added = add_song(store, 3)
    content.publish_capture(content.capture(content.pending()), 1003)
    assert worker._rank_recordings().after == 2
    assert added in ranked(store, 'explore')


def test_comfort_counts_listening_days_and_requires_a_rest(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('main', None, True)
    now = 1700000000
    keys = [add_song(store, i) for i in range(4)]
    events = [(keys[i], f'rank-video-{i}', now - (rest + day) * 86400)
              for i, (rest, plays) in enumerate([(45, 4), (80, 4), (3, 8), (60, 3)])
              for day in range(plays)]
    store.history.import_play_events(account, events)
    recording_ranking.run_batch(store, now)
    assert ranked(store, 'comfort') == [keys[1], keys[0]]


def test_global_fit_and_midpass_changes(file_backed_store, monkeypatch):
    store = file_backed_store
    keys = [add_song(store, i) for i in range(5)]
    scores = dict(zip(keys, [.95, .94, .05, .04, .01]))
    personal_score_cache.put(store, PersonalScores((), 1, 100, SimpleNamespace(scores=scores), {}, None))
    apply = store.recommendations.repository.apply_ranking_batch
    def changing(placements, progress, now, cuts):
        store.rec_model.record_feedback('home', keys[-1], 'dislike', now=now)
        apply(placements, progress, now, cuts)
    with monkeypatch.context() as patch:
        patch.setattr(store.recommendations.repository, 'apply_ranking_batch', changing)
        recording_ranking.run_batch(store, 1000, limit=2)
    assert set(ranked(store, 'explore')) == set(keys[-2:])
    recording_ranking.run_batch(store, 1001, limit=2)
    assert not recording_ranking.run_batch(store, 1002, limit=2)
    assert ranked(store, 'explore') == ranked(store, 'wheelhouse') == keys
    recording_ranking.run_batch(store, 1003)
    assert ranked(store, 'explore') == keys[:-1]
    assert WORKERS.read(store.conn, 'recording_rank_progress') == [0, 0]


def test_group_and_vibe_publication_keeps_completed_recording_edits(file_backed_store, monkeypatch):
    store = file_backed_store
    for i in range(6):
        add_song(store, i)
    recording_ranking.run_batch(store, 100)
    from yt_playlist.composition.vibe_readiness_pass import ReadinessPass
    from yt_playlist.rec.group_ranking import GroupPass
    home = store.recommendations.pool('home', 'all', 'explore')['id']
    new = add_song(store, 7)
    recording_ranking.run_batch(store, 201)
    GroupPass().run(store, 202)
    ReadinessPass().run(store, 203)
    assert store.recommendations.pool('home', 'all', 'explore')['id'] == home
    assert new in {row['key'] for row in store.recommendations.page('radio', 'all', 'membership')}
    assert new in ranked(store, 'explore')


def test_selection_excludes_new_dislike_and_removed_recording_before_rescoring(file_backed_store):
    store = file_backed_store
    keys = [add_song(store, i) for i in range(8)]
    recording_ranking.run_batch(store, 100)
    store.rec_model.record_feedback('home', keys[0], 'dislike', now=101)
    with store.conn:
        store.conn.execute('UPDATE recordings SET has_saved_source=0 WHERE identity_key=?', (keys[1],))
    assert set(ranked(store, 'wheelhouse')) == set(keys)
    def build(reader, lane, label, tracks, now, preparation):
        return {'tracks': tracks}
    cards = stored_home.unmodeled_cards(store, 102, card_builder=build)
    assert {track['key'] for card in cards for track in card['tracks']} == set(keys[2:])


def test_failed_early_content_yields_without_losing_request(file_backed_store, monkeypatch):
    store = file_backed_store
    with store.conn:
        content_work.enqueue(store.conn, ['broken', 'later'])
    worker = Preparation(store)
    worker.batch = 1
    worker.turns.source_turn = False
    with monkeypatch.context() as patch:
        def broken(*args):
            yield
            raise ValueError('unavailable input')
        patch.setattr(worker, '_capture', broken)
        with pytest.raises(ValueError, match='unavailable input'):
            worker.capture(1000)
    assert [k for k, _ in store.prepared_content.pending()] == ['later', 'broken']
    worker.turns.source_turn = False
    assert worker.capture(1001)
    assert [k for k, _ in store.prepared_content.pending()] == ['broken']
