"""Exercise real listening/group owners through scheduled grooming and reopening."""
import logging
from threading import Event, get_ident
from types import SimpleNamespace

import numpy as np
import pytest

from tests.model_refresh_support import seed
from tests.recommendation_support import seed_publication_subjects
from tests.store_fixture_support import bounded_consumer_schema, native_sql_calls, without_query_timing
from yt_playlist.controllers.recommendation_jobs import MaintenanceCommands
from yt_playlist.core.store import Store
from yt_playlist.library import mix_listening
from yt_playlist.rec import group_graph, group_viz, rec_params
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.repos import live_group_queries


pytestmark = pytest.mark.usefixtures('native_sql_calls', 'without_query_timing')


@pytest.fixture(scope='module')
def _pristine_current_schema():
    with bounded_consumer_schema((('techno', 'Techno'), ('jazz', 'Jazz'), ('rock', 'Rock'))) as schema:
        yield schema


def scheduled_groom(store, monkeypatch, now):
    ctx = SimpleNamespace(store=store, client_provider=dict, now_fn=lambda: now,
                          logger=logging.getLogger(__name__))
    worker = RecWorker(ctx)
    work, finished = worker.work, Event()
    periodic, advance, finalize = worker._periodic, worker._advance, work.coordinator.finalize
    turns, publications, errors, calculations = [], [], [], []
    capture = mix_listening._capture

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
                    errors.append((type(error).__name__, str(error)))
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

    def observed_finalize(callback, *args, **kwargs):
        def publish(*values, **options):
            publications.append(phase(getattr(callback, '__qualname__', type(callback).__name__)))
            return callback(*values, **options)
        return finalize(publish, *args, **kwargs)

    def observed_capture(reader, *args):
        calculations.append((reader._read_only, reader.conn is not store._connection,
                             work.coordinator.current, get_ident()))
        return capture(reader, *args)

    # Keep listening preparation, group admission, seeding, graph construction,
    # group grooming, ratings, and pending dispatch real. Other families have
    # separate independent checks and must not hide this family's outcome.
    with monkeypatch.context() as patch:
        for name in ('full_due', 'bundles_due', 'choices_due', 'tv_due'):
            patch.setattr(MaintenanceCommands, name, lambda *_args, **_kwargs: False)
        patch.setattr(worker.preparation, 'due', lambda *_args: False)
        patch.setattr(worker.tasks, 'stories_due', lambda: False)
        patch.setattr(worker.tasks, 'taste', lambda: False)
        patch.setattr(worker.tasks, 'home', lambda: False)
        patch.setattr(worker, '_poll_tv', lambda: False)
        patch.setattr(worker, '_periodic', selected_periodic)
        patch.setattr(worker, '_advance', observed_advance)
        patch.setattr(work.coordinator, 'finalize', observed_finalize)
        patch.setattr(mix_listening, '_capture', observed_capture)
        try:
            worker.start_ticker()
            assert finished.wait(30), 'The scheduled listening/group turn did not finish'
            assert work.wait(5)
            return {'turns': turns, 'publications': publications, 'errors': errors,
                    'listening_calculations': calculations}
        finally:
            worker.shutdown()
            worker.join(5)
            work.close_admission()
            work.coordinator.shutdown()
            assert work.coordinator.join(5)


def consumer_reading(store, now):
    with store.read_view() as reader:
        head = group_viz.prepared(reader)
        listening = mix_listening.read(reader, now)
        prior = mix_listening.group_prior(reader, head, now) if head else ({}, 0.)
        return {'direction': listening.direction('collaborative', now, 2),
                'head': head, 'prior': prior,
                'members': live_group_queries.member_keys(reader.conn),
                'initial_due': group_graph.initial_due(reader),
                'cursor': group_graph._cursor(reader)}


def assert_phases(result):
    assert not result['errors'], result['errors']
    assert result['turns'] and all(row[1:3] == (1, True) for row in result['turns'])
    assert result['publications'] and all(row[1:3] == (0, True) for row in result['publications'])
    assert all(row[:3] == (True, True, True) for row in result['listening_calculations'])


def test_scheduled_listening_and_groups_continue_with_new_plays_and_after_reopen(
        file_backed_store, monkeypatch, record_property, caplog):
    store = file_backed_store
    seed(store)
    outside = {'key': 'outside|not saved', 'video_id': 'outside', 'title': 'Outside',
               'artist': 'Not saved', 'genre': 'Techno'}
    seed_publication_subjects(store, [outside], unowned=[outside['key']])
    vectors = [(f'song {i:03}|artist {i}', np.array(
        [1., 0.] if i < 32 else [0., 1.], dtype=np.float32).tobytes()) for i in range(96)]
    store.rec_model.replace_rec_vectors(vectors + [(outside['key'], vectors[0][1])])
    rec_params.set_param(store, 'now_min_events', 2)
    account = next(account.id for account in store.accounts.get_accounts() if account.label == 'Listener')
    first = scheduled_groom(store, monkeypatch, 2000.)
    first_reading = consumer_reading(store, 2000.)
    record_property('entry_point', 'RecWorker.start_ticker -> actual scheduled _groom -> real Mix Tape listening preparation and PendingDispatch group work -> ordinary independent consumer read views')
    record_property('first_scheduled_phases', first)
    record_property('first_consumer_reading', {**first_reading,
        'direction': first_reading['direction'].tolist() if first_reading['direction'] is not None else None})
    assert_phases(first)
    assert first['listening_calculations']
    assert first_reading['direction'] is not None
    assert first_reading['direction'][0] > 0. and first_reading['direction'][1] == 0.
    # Raw catalog facts alone are not the group's accepted-input corpus. The
    # cold turn can prepare listening while group seeding correctly defers.
    assert first_reading['head'] is None and first_reading['members'] == {}
    keys = [key for key, _blob in vectors] + [outside['key']]
    with store.read_snapshot() as snapshot:
        assert snapshot.publish(lambda: store.prepared_content.enqueue_missing(keys))
    pending = store.prepared_content.pending(limit=len(keys))
    store.prepared_content.publish_capture(store.prepared_content.capture(pending), 2000.)
    record_property('controlled_accepted_input_count', len(store.taste_groups.corpus()))
    warm = scheduled_groom(store, monkeypatch, 2000.)
    first_reading = consumer_reading(store, 2000.)
    record_property('warm_scheduled_phases', warm)
    record_property('warm_consumer_reading', {**first_reading,
        'direction': first_reading['direction'].tolist() if first_reading['direction'] is not None else None})
    record_property('warm_worker_logs', caplog.text)
    assert_phases(warm)
    assert first_reading['head'] and first_reading['members']
    assert not first_reading['initial_due']
    assert outside['key'] not in first_reading['members']

    for i in (48, 49):
        store.history.record_play_event(account, f'song {i:03}|artist {i}', f'v{i}', 1990. + i - 48,
                                        source_timezone='UTC')
    second = scheduled_groom(store, monkeypatch, 2001.)
    second_reading = consumer_reading(store, 2001.)
    record_property('second_scheduled_phases', second)
    record_property('second_consumer_reading', {**second_reading,
        'direction': second_reading['direction'].tolist() if second_reading['direction'] is not None else None})
    assert_phases(second)
    assert second['listening_calculations']
    assert second_reading['direction'] is not None and second_reading['direction'][1] > 0.
    assert second_reading['prior'][0]
    assert set(second_reading['prior'][0]) <= {group['group_id'] for group in second_reading['head']['groups']}
    assert second_reading['cursor']
    assert set(second_reading['members']) <= store.rec_query.library_keys()
    assert outside['key'] not in second_reading['members']

    path = store._db_path
    store.conn.close()
    reopened = Store(path)
    try:
        reopened.init_schema()
        before = consumer_reading(reopened, 2002.)
        record_property('reopened_before_grooming', {**before, 'direction': None})
        assert before['members'] == second_reading['members']
        assert before['cursor'] == second_reading['cursor']
        assert before['direction'] is None
        third = scheduled_groom(reopened, monkeypatch, 2002.)
        final = consumer_reading(reopened, 2002.)
        failures = [row.getMessage() for row in caplog.records if row.exc_info]
        record_property('reopened_scheduled_phases', third)
        record_property('reopened_consumer_reading', {**final,
            'direction': final['direction'].tolist() if final['direction'] is not None else None})
        record_property('worker_failures', failures)
        assert_phases(third)
        assert third['listening_calculations']
        assert not failures, failures
        assert final['direction'] is not None and final['direction'][1] > 0.
        assert final['prior'][0] and final['head'] and final['members']
        assert not final['initial_due']
        assert outside['key'] not in final['members']
        assert set(final['members']) <= reopened.rec_query.library_keys()
    finally:
        reopened.conn.close()
