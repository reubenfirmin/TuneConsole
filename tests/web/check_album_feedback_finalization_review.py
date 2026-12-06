"""Exercise HTTP feedback capture, real recurring publication, and database reopen."""
from copy import deepcopy
from threading import Event, get_ident
import uuid

import pytest
from fastapi.testclient import TestClient

from tests.repos.test_album_aliases import release
from yt_playlist.core.playback_feedback import drain
from yt_playlist.core.store import Store
from yt_playlist.core.worker_coordinator import BACKGROUND
from yt_playlist.rec import choice_evidence
from yt_playlist.repos import album_feedback_storage
from yt_playlist.web.app import create_app


def test_uninterrupted_http_feedback_publishes_on_the_real_periodic_turn(
        file_backed_store, tmp_path, monkeypatch, record_property, caplog):
    store = file_backed_store
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path))
    account = store.accounts.upsert_account('Main', None, True)
    for browse in ('early-release', 'later-release'):
        choice_evidence.issue(store, 'albums', [{'id': browse}], 0,
                              context={}, opportunity_id=browse)
    while store.playback_feedback.pending():
        assert drain(store)
    app = create_app(store, lambda: {}, now_fn=lambda: 100., background_work=False)
    worker, work, finished = app.state.ctx.rec_worker, app.state.ctx.work, Event()
    worker.enabled = True
    periodic, turns = worker._periodic, []

    def selected_periodic(name, callback, interval, delay):
        if name == 'album feedback':
            def album_feedback():
                turns.append(('normal scheduled album feedback',
                              store.conn.execute('PRAGMA query_only').fetchone()[0],
                              work.coordinator.current, get_ident()))
                result = callback()
                work.coordinator.cancel('rec: ' + name)
                finished.set()
                return result
            periodic(name, album_feedback, interval, delay)

    monkeypatch.setattr(worker, '_periodic', selected_periodic)
    with TestClient(app, base_url='http://localhost') as http:
        for browse, kind in [('early-release', 'more'), ('later-release', 'known')]:
            reply = http.post('/album/feedback', data={
                'browse_id': browse, 'kind': kind, 'opportunity_id': browse})
            assert reply.status_code == 204, reply.text
        originals = album_feedback_storage.original(store.conn, account_id=account)
        assert set(originals) == {'early-release', 'later-release'}
        worker.start_ticker()
        assert finished.wait(10), 'The normal album-feedback turn did not finish'
        work.coordinator.call(lambda: None, priority=BACKGROUND)
        pending = store.album_feedback.pending_responses(after=0, limit=128)
        responses = store.rec_ledger.evidence().records('response')
        record_property('entry_point', 'HTTP POST /album/feedback -> RecWorker.start_ticker -> actual album-feedback periodic drain, no injected failure')
        record_property('original_judgments', originals)
        record_property('pending_intents', pending)
        record_property('published_responses', responses)
        record_property('scheduled_turns', turns)
        record_property('warning_log', caplog.text)
        assert turns and all(row[1:3] == (1, True) for row in turns)
        assert pending == []
        assert {(row['option_id'], row['observed_at'], row['details']['kind']) for row in responses} == {
            ('early-release', 100., 'more'), ('later-release', 100., 'known')}


@pytest.mark.parametrize('interruption', ['evidence-publication', 'queue-acknowledgement'])
def test_http_feedback_progresses_past_failed_item_and_recovers_exactly_after_reopen(
        file_backed_store, tmp_path, monkeypatch, record_property, caplog, interruption):
    store = file_backed_store
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path))
    main = store.accounts.upsert_account('Main', None, True)
    other = store.accounts.upsert_account('Other', 'other', False)
    for browse in ('first-release', 'second-release'):
        album = deepcopy(release())
        album['title'] = browse
        album['tracks'][0]['videoId'] = browse
        store.collection.observe_album_representation(browse, album)
        choice_evidence.issue(store, 'albums', [{'id': browse}], 0,
                              context={}, opportunity_id=browse)
    while store.playback_feedback.pending():
        assert drain(store)

    current, database, recovered, early_action = [None], [store], [False], [None]
    clock = [100.]
    turns, publications, responses, failures = [], [], [], []
    ledger_type, repository_type = type(store.rec_ledger.evidence()), type(store.album_feedback.repository)
    put, acknowledge = ledger_type.put, repository_type.acknowledge_response

    def phase(operation):
        return (operation, database[0].conn.execute('PRAGMA query_only').fetchone()[0],
                current[0].coordinator.current, get_ident())

    def observed_response(ledger, kind, identity, value, **kwargs):
        if kind == 'response':
            responses.append(phase('response:' + identity))
            if identity == early_action[0] and not recovered[0] and interruption == 'evidence-publication':
                failures.append(phase('early immutable response rejected'))
                raise OSError('Controlled immutable response publication failure')
        return put(ledger, kind, identity, value, **kwargs)

    def observed_acknowledgement(repository, action):
        if action == early_action[0] and not recovered[0] and interruption == 'queue-acknowledgement':
            failures.append(phase('early SQL acknowledgement rejected'))
            raise OSError('Controlled acknowledgement failure after immutable publication')
        return acknowledge(repository, action)

    monkeypatch.setattr(ledger_type, 'put', observed_response)
    monkeypatch.setattr(repository_type, 'acknowledge_response', observed_acknowledgement)

    def application(target, on_turn):
        app = create_app(target, lambda: {}, now_fn=lambda: clock[0], background_work=False)
        worker, work = app.state.ctx.rec_worker, app.state.ctx.work
        current[0] = work
        # Enable the real worker explicitly while retaining isolated app startup.
        # Keep the actual album-feedback registration, interval, target and drain.
        worker.enabled = True
        periodic, finalize = worker._periodic, work.coordinator.finalize

        def selected_periodic(name, callback, interval, delay):
            if name == 'album feedback':
                def album_feedback():
                    turns.append(phase('normal scheduled album feedback'))
                    result = callback()
                    on_turn(work)
                    return result
                periodic(name, album_feedback, interval, delay)

        def observed_finalize(callback, *args, **kwargs):
            def publish(*values, **options):
                publications.append(phase(getattr(callback, '__qualname__', type(callback).__name__)))
                return callback(*values, **options)
            return finalize(publish, *args, **kwargs)

        monkeypatch.setattr(worker, '_periodic', selected_periodic)
        monkeypatch.setattr(work.coordinator, 'finalize', observed_finalize)
        return app

    later_done = Event()

    def first_turn(work):
        pending = store.album_feedback.pending_responses(after=0, limit=128)
        published = store.rec_ledger.evidence().records('response')
        if ({row['option_id'] for row in published if row['kind'] == 'feedback'} >= {'second-release'}
                and len(pending) == 1 and pending[0]['action_id'] == early_action[0]):
            work.coordinator.cancel('rec: album feedback')
            later_done.set()

    first = application(store, first_turn)
    with TestClient(first, base_url='http://localhost') as http:
        for browse, kind, at in [('first-release', 'more', 100.), ('second-release', 'known', 101.)]:
            clock[0] = at
            reply = http.post('/album/feedback', data={
                'browse_id': browse, 'kind': kind, 'opportunity_id': browse})
            assert reply.status_code == 204, reply.text
        originals = album_feedback_storage.original(store.conn, account_id=main)
        early_action[0] = originals['first-release']['action_id']
        assert len(store.album_feedback.pending_responses(after=0, limit=128)) == 2
        first.state.ctx.rec_worker.start_ticker()
        progressed = later_done.wait(10)
        record_property('initial_scheduled_turns', turns)
        record_property('initial_publication_phases', publications)
        record_property('initial_immutable_response_phases', responses)
        record_property('initial_controlled_failure_phases', failures)
        record_property('initial_pending_intents', store.album_feedback.pending_responses(after=0, limit=128))
        record_property('initial_saved_responses', store.rec_ledger.evidence().records('response'))
        record_property('initial_warning_log', caplog.text)
        assert progressed, {
            'message': 'The real periodic worker did not publish the independent later choice',
            'scheduled_turns': turns, 'publications': publications, 'responses': responses,
            'failures': failures, 'enabled': first.state.ctx.rec_worker.enabled,
            'ticker_started': first.state.ctx.rec_worker._ticker_started,
            'paused': store.activity_paused,
            'pending': store.album_feedback.pending_responses(after=0, limit=128),
            'published': store.rec_ledger.evidence().records('response')}
        current[0].coordinator.call(lambda: None, priority=BACKGROUND)
        first_pending = store.album_feedback.pending_responses(after=0, limit=128)
        first_responses = {row['id']: row for row in store.rec_ledger.evidence().records('response')}
        saved_bytes = {action: store.rec_ledger.evidence()._path('response', action).read_bytes()
                       for action in first_responses}
        record_property('first_original_judgments', originals)
        record_property('first_pending_intents', first_pending)
        record_property('first_published_responses', first_responses)
        assert [row['action_id'] for row in first_pending] == [early_action[0]]
        later_action = originals['second-release']['action_id']
        assert first_responses[later_action]['observed_at'] == 101.
        assert first_responses[later_action]['details'] == {'kind': 'known'}
        assert (early_action[0] in first_responses) == (interruption == 'queue-acknowledgement')
        assert album_feedback_storage.original(store.conn, account_id=other) == {}

    path = store._db_path
    store.conn.close()
    reopened = Store(path)
    database[0], recovered[0], clock[0] = reopened, True, 2000.
    try:
        reopened.init_schema()
        reopened.accounts.upsert_account('Main', None, False)
        reopened.accounts.upsert_account('Other', 'other', True)
        finished, cleared, stage = Event(), Event(), ['recover']

        def second_turn(work):
            pending = reopened.album_feedback.pending_responses(after=0, limit=128)
            if not pending:
                if stage[0] == 'recover':
                    finished.set()
                else:
                    work.coordinator.cancel('rec: album feedback')
                    cleared.set()

        second = application(reopened, second_turn)
        with TestClient(second, base_url='http://localhost') as http:
            second.state.ctx.rec_worker.start_ticker()
            assert finished.wait(10), 'The real periodic worker did not finish retained feedback after reopen'
            current[0].coordinator.call(lambda: None, priority=BACKGROUND)
            before_clear = {row['id']: row for row in reopened.rec_ledger.evidence().records('response')}
            assert set(before_clear) == {row['action_id'] for row in originals.values()}
            for browse, kind, at in [('first-release', 'more', 100.), ('second-release', 'known', 101.)]:
                row = before_clear[originals[browse]['action_id']]
                assert (row['opportunity_id'], row['option_id'], row['kind'], row['observed_at'], row['details']) == (
                    browse, browse, 'feedback', at, {'kind': kind})
            for action, encoded in saved_bytes.items():
                assert reopened.rec_ledger.evidence()._path('response', action).read_bytes() == encoded
            assert album_feedback_storage.original(reopened.conn) == {}
            assert album_feedback_storage.original(reopened.conn, account_id=main) == originals
            assert {row['account_id'] for row in reopened.conn.execute('SELECT account_id FROM album_feedback')} == {main}

            def restore_account():
                reopened.accounts.upsert_account('Other', 'other', False)
                reopened.accounts.upsert_account('Main', None, True)

            current[0].command(restore_account)
            clock[0] = 2001.
            # Set this only after capture; the idle periodic turn must not
            # mistake an empty queue before the clear for completed withdrawal.
            reply = http.post('/album/feedback', data={'browse_id': 'first-release', 'kind': 'clear'})
            assert reply.status_code == 204, reply.text
            stage[0] = 'clear'
            assert cleared.wait(10), 'The real periodic worker did not finish the HTTP withdrawal'
            current[0].coordinator.call(lambda: None, priority=BACKGROUND)
            final = {row['id']: row for row in reopened.rec_ledger.evidence().records('response')}
            withdrawal = uuid.uuid5(uuid.NAMESPACE_URL, 'album-feedback-withdrawal:' + early_action[0]).hex
            assert set(final) == set(before_clear) | {withdrawal}
            for action, response in before_clear.items():
                assert final[action] == response
            assert (final[withdrawal]['kind'], final[withdrawal]['opportunity_id'], final[withdrawal]['observed_at'],
                    final[withdrawal]['details']) == ('withdraw', 'first-release', 2001., {'action_id': early_action[0]})
            assert album_feedback_storage.original(reopened.conn) == {'second-release': originals['second-release']}
            assert album_feedback_storage.original(reopened.conn, account_id=other) == {}
            assert reopened.album_feedback.pending_responses(after=0, limit=128) == []
            record_property('entry_point', 'HTTP POST /album/feedback; RecWorker.start_ticker -> actual album-feedback periodic drain; Store/app reopen; HTTP clear')
            record_property('interruption', interruption)
            record_property('final_published_responses', final)
            record_property('final_remaining_judgments', album_feedback_storage.original(reopened.conn))
            record_property('final_pending_intents', reopened.album_feedback.pending_responses(after=0, limit=128))
            record_property('scheduled_turns', turns)
            record_property('publication_phases', publications)
            record_property('immutable_response_phases', responses)
            record_property('controlled_failure_phases', failures)
            assert turns and all(row[1:3] == (1, True) for row in turns)
            assert responses and all(row[2] is True for row in responses)
            assert publications and all(row[1:3] == (0, True) for row in publications)
            assert failures and all(row[2] is True for row in failures)
            if interruption == 'queue-acknowledgement':
                assert all(row[1] == 0 for row in failures)
    finally:
        reopened.conn.close()
