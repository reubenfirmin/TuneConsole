"""Background scoring leaves the previous ranks usable until a whole turn commits."""
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from tests.rec.test_recording_ranking import add_song, ranked
from yt_playlist.rec import recording_ranking
from yt_playlist.repos import individual_rankings
from yt_playlist.repos.state_document_files import WORKERS


def test_foreground_reads_and_import_while_scoring(file_backed_store, monkeypatch):
    store = file_backed_store
    first = add_song(store, 1)
    recording_ranking.run_batch(store, 100)
    second = add_song(store, 2)
    ready, resume = threading.Event(), threading.Event()
    calculate = recording_ranking._placements

    def paused(*args):
        placements = calculate(*args)
        ready.set()
        assert resume.wait(10)
        return placements

    monkeypatch.setattr(recording_ranking, '_placements', paused)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(recording_ranking.run_batch, store, 200)
        try:
            assert ready.wait(10)
            assert ranked(store, 'explore') == [first]
            third = add_song(store, 3)
        finally:
            resume.set()
        future.result(10)
    assert set(ranked(store, 'explore')) == {first, second}
    recording_ranking.run_batch(store, 300)
    assert set(ranked(store, 'explore')) == {first, second, third}


def test_failed_batch_keeps_all_lists_and_resume_point(file_backed_store, monkeypatch):
    store = file_backed_store
    first = add_song(store, 1)
    recording_ranking.run_batch(store, 100)
    before = WORKERS.read(store.conn, 'recording_rank_progress')
    second = add_song(store, 2)
    revise = individual_rankings.revise

    def interrupted(conn, surface, *args):
        revise(conn, surface, *args)
        if surface == 'radio':
            raise OSError('interrupted')

    with monkeypatch.context() as patch:
        patch.setattr(individual_rankings, 'revise', interrupted)
        with pytest.raises(OSError, match='interrupted'):
            recording_ranking.run_batch(store, 200)
    assert WORKERS.read(store.conn, 'recording_rank_progress') == before
    assert ranked(store, 'explore') == [first]
    assert not store.conn.execute('SELECT 1 FROM recommendation_candidates WHERE evaluated_at=200').fetchone()
    recording_ranking.run_batch(store, 300)
    assert set(ranked(store, 'explore')) == {first, second}
