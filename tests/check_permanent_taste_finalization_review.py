"""Exercise permanent learning on the real scheduled grooming/dispatch path."""
import logging
from threading import Event, get_ident
from types import SimpleNamespace

from yt_playlist.controllers.recommendation_jobs import MaintenanceCommands
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE, PERMANENT_WORK
from yt_playlist.core.store import Store
from yt_playlist.rec import permanent_taste
from yt_playlist.rec.rec_worker import RecWorker

DAY = 86400


def scheduled_learning(store, monkeypatch, now):
    ctx = SimpleNamespace(store=store, client_provider=dict, now_fn=lambda: now,
                          logger=logging.getLogger(__name__))
    worker = RecWorker(ctx)
    work, finished = worker.work, Event()
    periodic, advance, finalize = worker._periodic, worker._advance, work.coordinator.finalize
    collect = permanent_taste._collect
    turns, publications, collections, failures = [], [], [], []

    def phase(operation):
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                work.coordinator.current, get_ident())

    def selected_periodic(name, callback, interval, delay):
        if name == 'recommendation grooming':
            def groom():
                turns.append(phase('normal scheduled grooming'))
                try:
                    return callback()
                except Exception as error:
                    failures.append((type(error).__name__, str(error)))
                    finished.set()
                    raise
                finally:
                    work.coordinator.cancel('rec: ' + name)
            periodic(name, groom, interval, delay)

    def observed_advance():
        turns.append(phase('normal pending dispatch'))
        result = advance()
        if result is None:
            finished.set()
        return result

    def observed_collect(reader, *args):
        collections.append((*phase('actual dated evidence collection'), reader._read_only,
                            reader.conn is store._connection))
        return collect(reader, *args)

    def observed_finalize(callback, *args, **kwargs):
        def publish(*values, **options):
            publications.append(phase(getattr(callback, '__qualname__', type(callback).__name__)))
            return callback(*values, **options)
        return finalize(publish, *args, **kwargs)

    with monkeypatch.context() as scoped:
        for name in ('full_due', 'groups_due', 'bundles_due', 'choices_due', 'tv_due'):
            scoped.setattr(MaintenanceCommands, name, lambda *_args, **_kwargs: False)
        scoped.setattr(worker.preparation, 'due', lambda *_args: False)
        scoped.setattr(worker.tasks, 'stories_due', lambda: False)
        scoped.setattr(worker.tasks, 'home', lambda: False)
        scoped.setattr(worker, '_poll_tv', lambda: False)
        scoped.setattr(worker, '_periodic', selected_periodic)
        scoped.setattr(worker, '_advance', observed_advance)
        scoped.setattr(work.coordinator, 'finalize', observed_finalize)
        scoped.setattr(permanent_taste, '_collect', observed_collect)
        try:
            worker.start_ticker()
            assert finished.wait(20), 'Normal scheduled permanent learning did not finish'
            assert work.wait(5)
            return {'turns': turns, 'publications': publications,
                    'collections': collections, 'failures': failures}
        finally:
            worker.shutdown()
            worker.join(5)
            work.close_admission()
            work.coordinator.shutdown()
            assert work.coordinator.join(5)


def test_scheduled_permanent_learning_publishes_current_resumes_history_and_adds_new_play(
        file_backed_store, monkeypatch, record_property, caplog):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    keys = {}
    for video, title, artist, genre in (
            ('dated', 'Dated song', 'Dated artist', 'techno'),
            ('dated-alternate', 'Another dated song', 'Dated artist', 'techno'),
            ('same-day', 'One day song', 'One day artist', 'rock')):
        source = store.tracks.upsert_track(video, title, artist)
        store.tracks.set_track_genre(source, genre)
        keys[video] = store.tracks.identity_key_for_video(video)
    start = 20 * DAY + 3600.
    for index in range(permanent_taste.PAGE_SIZE):
        video = 'dated' if index % 2 == 0 else 'dated-alternate'
        assert store.history.record_play_event(account, keys[video], video, start + 120 * index,
                                                source_timezone='UTC')
    for day in (1, 2):
        assert store.history.record_play_event(account, keys['dated'], 'dated', start + day * DAY,
                                                source_timezone='UTC')
    for index in range(3):
        assert store.history.record_play_event(account, keys['same-day'], 'same-day', start + 1000 + 2000 * index,
                                                source_timezone='UTC')
    store.tracks.record_item_ratings(account, {'dated': 'LIKE'}, source='api', now=start + 2 * DAY + 10)
    store.tracks.record_item_ratings(account, {'same-day': 'LIKE'}, source='api', now=start + 1100)
    now = start + 2 * DAY + 100
    first_phases = scheduled_learning(store, monkeypatch, now)
    first = store.rec_proposals.get_proposals(PERMANENT_SURFACE)
    checkpoint = store.rec_proposals.get_proposals(PERMANENT_WORK)
    first_weights = store.rec_model.baseline_weights(now)
    record_property('first_publication', first)
    record_property('first_checkpoint', checkpoint)
    record_property('first_baseline', first_weights)
    record_property('first_phases', first_phases)
    assert first and first.get('partial') and checkpoint
    assert first['facets']['artist:Dated artist']['days'] == 3
    assert first_weights['artist:Dated artist'] > 1.
    assert 'artist:One day artist' not in first_weights

    store.conn.close()
    reopened = Store(store._db_path)
    try:
        reopened.init_schema()
        assert reopened.rec_proposals.get_proposals(PERMANENT_SURFACE) == first
        assert reopened.rec_proposals.get_proposals(PERMANENT_WORK) == checkpoint
        assert reopened.rec_model.baseline_weights(now) == first_weights
        second_phases = scheduled_learning(reopened, monkeypatch, now + 1.)
        second = reopened.rec_proposals.get_proposals(PERMANENT_SURFACE)
        record_property('reopened_completed_publication', second)
        record_property('reopened_completed_checkpoint', reopened.rec_proposals.get_proposals(PERMANENT_WORK))
        record_property('second_phases', second_phases)
        assert not second.get('partial')
        assert reopened.rec_proposals.get_proposals(PERMANENT_WORK) == {}
        assert second['facets']['artist:Dated artist']['days'] == 3
        assert second['facets']['artist:One day artist']['days'] == 1
        assert reopened.rec_model.baseline_weights(now + 1.)['artist:Dated artist'] > 1.
        assert 'artist:One day artist' not in reopened.rec_model.baseline_weights(now + 1.)
        later = start + 3 * DAY
        assert reopened.history.record_play_event(account, keys['dated'], 'dated', later,
                                                  source_timezone='UTC')
        third_phases = scheduled_learning(reopened, monkeypatch, later + 10.)
        final = reopened.rec_proposals.get_proposals(PERMANENT_SURFACE)
        final_weights = reopened.rec_model.baseline_weights(later + 10.)
        record_property('entry_point', 'RecWorker.start_ticker -> actual recommendation-grooming registration -> real PendingDispatch taste -> permanent_taste current/history publication -> ordinary baseline consumer')
        record_property('later_publication', final)
        record_property('later_baseline', final_weights)
        record_property('third_phases', third_phases)
        assert final['facets']['artist:Dated artist']['days'] == 4
        assert any(event['key'] == keys['dated'] and event['source'] == 'Play' and event['at'] == later
                   for event in final['evidence']['artist:Dated artist'])
        assert final_weights['artist:Dated artist'] > 1.
        assert 'artist:One day artist' not in final_weights
        for phases in (first_phases, second_phases, third_phases):
            assert not phases['failures']
            assert phases['turns'] and all(row[1:3] == (1, True) for row in phases['turns'])
            assert phases['collections'] and all(row[1:3] == (1, True) and row[4:] == (True, False)
                                                 for row in phases['collections'])
            assert phases['publications'] and all(row[1:3] == (0, True) for row in phases['publications'])
        errors = [row.getMessage() for row in caplog.records if row.exc_info and row.levelno >= 30]
        record_property('worker_failures', errors)
        assert not errors, errors
    finally:
        reopened.conn.close()
