"""Resolve pending ratings through real grooming and retain evidence across reopen."""
import logging
from threading import Event, get_ident
from types import SimpleNamespace

import pytest

from yt_playlist.controllers.recommendation_jobs import MaintenanceCommands
from yt_playlist.core.store import Store
from yt_playlist.core.worker_coordinator import require_compute_phase
from yt_playlist.library import ratings
from yt_playlist.rec.rec_worker import RecWorker


@pytest.mark.parametrize('initial_problem', [
    'disconnected', 'provider-failure', 'wrong-video', 'publication-failure'])
def test_grooming_resolves_independent_ratings_and_preserves_newer_unlike_across_reopen(
        file_backed_store, monkeypatch, record_property, initial_problem):
    store = file_backed_store
    early = store.accounts.upsert_account('Early account', None, True)
    later = store.accounts.upsert_account('Later account', 'later', False)
    liked = [store.playlists.upsert_playlist(account, 'LM', 'Liked Music', 0, '', 1)
             for account in (early, later)]
    ratings.record_confirmed(store, early, 'early', 'LIKE', 100.)
    ratings.record_confirmed(store, later, 'later', 'LIKE', 110.)
    ratings.record_confirmed(store, later, 'changed', 'LIKE', 120.)
    database, current, recovered = [store], [None], [False]
    providers, publications, turns, failures, urgent = [], [], [], [], []

    def phase(operation):
        return (operation, database[0].conn.execute('PRAGMA query_only').fetchone()[0],
                current[0].coordinator.current, get_ident())

    def newer_unlike():
        urgent.append(phase('newer unlike'))
        ratings.record_confirmed(database[0], later, 'changed', 'INDIFFERENT', 130.)

    def song(video):
        require_compute_phase()
        providers.append(phase('song:' + video))
        if video == 'early' and not recovered[0]:
            if initial_problem == 'provider-failure':
                raise OSError('Controlled temporary metadata failure')
            if initial_problem == 'wrong-video':
                return {'videoDetails': {'videoId': 'different-video', 'title': 'Wrong song',
                                         'author': 'Wrong artist'}}
        if video == 'changed' and not recovered[0]:
            pending = current[0].submit(newer_unlike)
            current[0].checkpoint()
            pending.result(timeout=5)
        return {'videoDetails': {'videoId': video, 'title': video.title() + ' song',
                                 'author': 'Artist'}}

    provider = SimpleNamespace(get_song=song)

    def clients():
        result = {later: provider}
        if recovered[0] or initial_problem != 'disconnected':
            result[early] = provider
        return result

    repository_type = type(store.tracks.repository)
    create_recording = repository_type.create_recording

    def interrupted_publication(repository, temporary_key, title, artist, now):
        if title == 'Early song' and initial_problem == 'publication-failure' and not recovered[0]:
            failures.append(phase('early publication rejected'))
            raise OSError('Controlled rejection inside local recording publication')
        return create_recording(repository, temporary_key, title, artist, now)

    monkeypatch.setattr(repository_type, 'create_recording', interrupted_publication)
    monkeypatch.setattr(ratings, 'with_retry', lambda target: target())
    # Preserve the normal grooming admission, queued rating job, finalizers, and
    # exact-item projections. Other feature families have independent checks.
    for name in ('groups_due', 'full_due', 'bundles_due', 'choices_due', 'tv_due'):
        monkeypatch.setattr(MaintenanceCommands, name, lambda *_args, **_kwargs: False)

    def run_grooming():
        ctx = SimpleNamespace(store=database[0], client_provider=clients, now_fn=lambda: 200.,
                              logger=logging.getLogger(__name__))
        worker = RecWorker(ctx)
        work, finished = worker.work, Event()
        current[0] = work
        periodic, advance, finalize = worker._periodic, worker._advance, work.coordinator.finalize

        def selected_periodic(name, target, interval, delay):
            if name == 'recommendation grooming':
                def groom():
                    turns.append(phase('normal scheduled grooming'))
                    result = target()
                    work.coordinator.cancel('rec: ' + name)
                    return result
                periodic(name, groom, interval, delay)

        def observed_advance():
            turns.append(phase('normal pending dispatch'))
            result = advance()
            if result is None:
                finished.set()
            return result

        def observed_finalize(target, *args, **kwargs):
            def publish(*values, **options):
                publications.append(phase(getattr(target, '__qualname__', type(target).__name__)))
                return target(*values, **options)
            return finalize(publish, *args, **kwargs)

        monkeypatch.setattr(worker, '_periodic', selected_periodic)
        monkeypatch.setattr(worker, '_advance', observed_advance)
        monkeypatch.setattr(work.coordinator, 'finalize', observed_finalize)
        monkeypatch.setattr(worker, '_prepare_mix_listening', lambda: None)
        monkeypatch.setattr(worker.preparation, 'due', lambda *_args: False)
        monkeypatch.setattr(worker.tasks, 'stories_due', lambda: False)
        monkeypatch.setattr(worker.tasks, 'taste', lambda: False)
        monkeypatch.setattr(worker.tasks, 'home', lambda: False)
        monkeypatch.setattr(worker, '_poll_tv', lambda: False)
        try:
            worker.start_ticker()
            assert finished.wait(10), 'The ordinary grooming dispatch did not finish'
            assert work.wait(5)
        finally:
            worker.shutdown()
            worker.join(5)
            work.close_admission()
            work.coordinator.shutdown()
            assert work.coordinator.join(5)

    run_grooming()
    record_property('entry_point', 'RecWorker.start_ticker -> scheduled _groom -> PendingDispatch -> ServingTasks.ratings')
    record_property('initial_problem', initial_problem)
    record_property('first_early_rating', store.tracks.item_rating(early, 'early'))
    record_property('first_early_pending', store.tracks.pending_action_ratings(early))
    record_property('first_learned_likes', store.rec_model.recent_liked_with_ts())
    record_property('first_changed_rating', store.tracks.item_rating(later, 'changed'))
    assert store.tracks.identity_key_for_video('early') is None
    assert store.tracks.item_rating(early, 'early') == {
        'status': 'LIKE', 'source': 'api', 'observed_at': 100.}
    assert store.tracks.pending_action_ratings(early) == [
        {'video_id': 'early', 'status': 'LIKE', 'observed_at': 100.}]
    assert store.rec_model.recent_liked_with_ts() == [('later song|artist', 110.)]
    assert store.tracks.item_rating(later, 'changed') == {
        'status': 'INDIFFERENT', 'source': 'api', 'observed_at': 130.}

    path = store._db_path
    store.conn.close()
    reopened = Store(path)
    database[0], recovered[0] = reopened, True
    try:
        reopened.init_schema()
        first_calls = len(providers)
        run_grooming()
        learned = reopened.rec_model.recent_liked_with_ts()
        record_property('final_learned_likes', learned)
        record_property('final_early_rating', reopened.tracks.item_rating(early, 'early'))
        record_property('final_changed_rating', reopened.tracks.item_rating(later, 'changed'))
        record_property('final_pending', {account: reopened.tracks.pending_action_ratings(account)
                                         for account in (early, later)})
        record_property('provider_phases', providers)
        record_property('publication_phases', publications)
        record_property('scheduled_turns', turns)
        record_property('rejected_publications', failures)
        record_property('urgent_command_phases', urgent)
        record_property('liked_music_memberships', [reopened.playlists.get_playlist_track_ids(key)
                                                    for key in liked])
        assert set(learned) == {('early song|artist', 100.), ('later song|artist', 110.)}
        assert reopened.tracks.item_rating(early, 'early')['observed_at'] == 100.
        assert reopened.tracks.item_rating(later, 'early') is None
        assert reopened.tracks.item_rating(early, 'later') is None
        assert reopened.tracks.item_rating(later, 'changed') == {
            'status': 'INDIFFERENT', 'source': 'api', 'observed_at': 130.}
        assert [row[0] for row in providers[first_calls:]] == ['song:early']
        assert all(reopened.tracks.pending_action_ratings(account) == [] for account in (early, later))
        assert all(not reopened.tracks.song_library_membership(video)['owned']
                   for video in ('early', 'later', 'changed'))
        assert all(reopened.playlists.get_playlist_track_ids(key) == [] for key in liked)
        assert providers and all(row[1:3] == (1, True) for row in providers + turns)
        assert publications and all(row[1:3] == (0, True) for row in publications)
        assert len(urgent) == 1 and urgent[0][1:3] == (0, True)
        assert bool(failures) == (initial_problem == 'publication-failure')
        assert all(row[1:3] == (0, True) for row in failures)
    finally:
        reopened.conn.close()
