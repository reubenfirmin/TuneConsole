"""Independent learning outcomes after HTTP capture and ordinary scheduled work."""
from threading import Event

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.home_fixture_support import without_metadata_providers
from tests.rec.test_choice_bandit import menu, modes
from tests.rec.test_compact_choice_capture import prepared
from tests.store_fixture_support import bounded_consumer_schema
from tests.test_rating_capture import eventually
from yt_playlist.controllers.recommendation_jobs import MaintenanceCommands
from yt_playlist.core import updatecheck
from yt_playlist.core.onboarding_progress import MAIN_PATH
from yt_playlist.core.store import Store
from yt_playlist.rec import choice_bandit, choice_evidence as choices, mode_eval, rec_params
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.usefixtures('without_metadata_providers')


@pytest.fixture(scope='module')
def _pristine_current_schema():
    with bounded_consumer_schema((('jazz', 'Jazz'), ('house', 'House'))) as schema:
        yield schema


def scheduled_home(app, monkeypatch, *, current=True):
    """Use the real grooming registration, dispatch, Home stages and publisher."""
    ctx = app.state.ctx
    worker, work, finished = ctx.rec_worker, ctx.work, Event()
    periodic, advance = worker._periodic, worker._advance
    turns, writes = [], []
    owner = type(ctx.store.rec_proposals)
    put = owner.put_proposals

    def publish(repository, surface, *args, **kwargs):
        if surface in ('listening_choices', 'choice_bandit', 'choice_interests'):
            writes.append((surface, ctx.store.conn.execute('PRAGMA query_only').fetchone()[0],
                           work.coordinator.current))
        return put(repository, surface, *args, **kwargs)

    def selected_periodic(name, callback, interval, delay):
        if name == 'recommendation grooming':
            def groom():
                turns.append((ctx.store.conn.execute('PRAGMA query_only').fetchone()[0],
                              work.coordinator.current))
                try:
                    return callback()
                finally:
                    work.coordinator.cancel('rec: ' + name)
            periodic(name, groom, interval, delay)

    def observed_advance():
        result = advance()
        if result is None:
            finished.set()
        return result

    with monkeypatch.context() as scoped:
        scoped.setattr(worker, 'enabled', True)
        for name in ('full_due', 'groups_due', 'bundles_due', 'tv_due', 'choices_due'):
            scoped.setattr(MaintenanceCommands, name, lambda *_args, **_kwargs: False)
        scoped.setattr(worker.preparation, 'due', lambda *_args: False)
        scoped.setattr(worker.tasks, 'stories_due', lambda: False)
        scoped.setattr(worker.tasks, 'ratings', set)
        scoped.setattr(worker.tasks, 'taste', lambda: False)
        scoped.setattr(worker, '_poll_tv', lambda: False)
        scoped.setattr(worker, '_periodic', selected_periodic)
        scoped.setattr(worker, '_advance', observed_advance)
        scoped.setattr(owner, 'put_proposals', publish)
        if worker._ticker_started:
            selected_periodic('recommendation grooming', worker._groom, 900, 0)
        else:
            worker.start_ticker()
        assert finished.wait(20), 'The ordinary scheduled Home job did not finish'
        assert work.wait(5)
    report = ctx.store.rec_proposals.get_proposals('listening_choices')
    assert report and report['at'] <= ctx.now_fn()
    if current:
        assert report['at'] == ctx.now_fn()
    assert turns and all(row == (1, True) for row in turns), turns
    if current:
        assert writes, 'The scheduled job did not publish a report'
    assert all(row[1:] == (0, True) for row in writes), writes
    return report, {'grooming': turns, 'publications': writes}


def respond(http, opportunity, option, kind):
    response = http.post('/home/listening-response', json={
        'opportunity_id': opportunity, 'option_id': option, 'kind': kind})
    assert response.status_code == 204, response.text


def test_home_http_learning_keeps_original_album_features_across_restart_and_correction(
        file_backed_store, monkeypatch, record_property):
    store, clock = file_backed_store, [1000.]
    monkeypatch.setattr(updatecheck, 'is_dev_install', lambda: True)
    account = store.accounts.upsert_account('Main', None, True)
    store.onboarding_progress.record(999, usable=MAIN_PATH, setup_complete=True)
    _, pool, _ = prepared(store)
    app = create_app(store, lambda: {account: FakeClient()},
                     now_fn=lambda: clock[0], background_work=False)
    with TestClient(app, base_url='http://localhost') as http:
        page = http.get('/?panel=album-choices&fragment=true')
        assert page.status_code == 200
        import re
        opportunity, = set(re.findall(r'data-choice-opportunity="([^"]+)"', page.text))
        held = choices.opportunity(store, opportunity)
        assert len(held['options']) == 4
        selected = min(held['options'], key=lambda option: option['score'])
        for kind in ('visible', 'open', 'choice', 'choice'):
            clock[0] += 1
            respond(http, opportunity, selected['id'], kind)
        eventually(lambda: not store.choice_capture.pending())
        _, replacement, _ = app.state.ctx.work.command(prepared, store, offset=2)
        assert replacement != pool
        clock[0] += 1
        report, phases = scheduled_home(app, monkeypatch)
        row = report['formats']['albums']
        assert (row['offered'], row['visible'], row['opens'], row['choices']) == (1, 1, 1, 1)
        assert row['top_choice_rate'] == 1
        interests = store.rec_proposals.get_proposals('choice_interests')
        learned, = [row for row in interests['contexts'] if row['format'] == 'albums']
        assert learned['option_id'] == selected['id']
        assert learned['feature'] == selected['feature']
        assert learned['opportunity_id'] == opportunity
        events = store.rec_ledger.evidence().records('response')
        assert sum(event['kind'] == 'choice' for event in events) == 1
        record_property('original_pool', pool)
        record_property('replacement_pool', replacement)
        record_property('initial_report', report)
        record_property('initial_interests', interests)
        record_property('initial_phases', phases)

    reopened = Store.open_current(store._db_path)
    try:
        clock[0] += 1
        app = create_app(reopened, lambda: {account: FakeClient()},
                         now_fn=lambda: clock[0], background_work=False)
        with TestClient(app, base_url='http://localhost'):
            assert reopened.rec_proposals.get_proposals('listening_choices') == report
            assert choices.respond(reopened, opportunity, 'withdraw', clock[0],
                details={'action_id': f"{opportunity}:choice:{selected['id']}"})
            eventually(lambda: not reopened.choice_capture.pending())
            clock[0] += 1
            corrected, phases = scheduled_home(app, monkeypatch)
            assert corrected['formats']['albums']['choices'] == 0
            assert not reopened.rec_proposals.get_proposals('choice_interests')['contexts']
            historical = app.state.ctx.work.run_worker('home', choices.replay, reopened, report['at'])
            assert historical['formats']['albums']['choices'] == 1
            assert reopened.rec_proposals.get_proposals('listening_choices') == corrected
            record_property('corrected_report', corrected)
            record_property('historical_replay', historical)
            record_property('correction_phases', phases)
    finally:
        reopened.conn.close()


def test_scheduled_reports_admit_future_events_and_reject_future_predictive_context(
        file_backed_store, monkeypatch, record_property):
    store, clock = file_backed_store, [100.]
    monkeypatch.setattr(updatecheck, 'is_dev_install', lambda: True)
    account = store.accounts.upsert_account('Main', None, True)
    app = create_app(store, lambda: {account: FakeClient()},
                     now_fn=lambda: clock[0], background_work=False)
    with TestClient(app, base_url='http://localhost') as http:
        future = choices.issue(store, 'albums', [{'id': 'future-album', 'score': .9}],
            200., context={'at': 200.}, opportunity_id='future-event')
        eventually(lambda: not store.choice_capture.pending())
        before, before_phases = scheduled_home(app, monkeypatch)
        assert before['source_opportunities'] == 0
        assert before['refresh']['next_at'] == 200.
        clock[0] = 199.
        cached, cached_phases = scheduled_home(app, monkeypatch, current=False)
        assert cached == before
        assert cached_phases['publications'] == []
        clock[0] = 200.
        admitted, admitted_phases = scheduled_home(app, monkeypatch)
        assert admitted['source_opportunities'] == 1
        clock[0] = 201.
        app.state.ctx.work.command(rec_params.set_param, store, 'choice_halflife_d', 14)
        revised, revised_phases = scheduled_home(app, monkeypatch)
        assert revised['home_format']['half_life_days'] == 14
        context_future = choices.issue(store, 'albums', [{'id': 'a', 'score': 1.}],
            clock[0], context={'at': 400.}, opportunity_id='future-context')
        for kind in ('visible', 'choice'):
            clock[0] += 1
            respond(http, context_future, 'a', kind)
        eventually(lambda: not store.choice_capture.pending())
        clock[0] += 1
        report, phases = scheduled_home(app, monkeypatch)
        replay = app.state.ctx.work.run_worker('choices', choices.replay, store, clock[0])
        assert replay['formats']['albums']['future_context'] == 1
        assert replay['formats']['albums']['scored'] == 0
        assert replay['formats']['albums']['choices'] == 1
        clock[0] += 1
        assert choices.respond(store, context_future, 'withdraw', clock[0],
            details={'action_id': f'{context_future}:choice:a'})
        eventually(lambda: not store.choice_capture.pending())
        clock[0] += 1
        corrected, corrected_phases = scheduled_home(app, monkeypatch)
        assert corrected['formats']['albums']['choices'] == 0
        historical = app.state.ctx.work.run_worker('choices', choices.replay, store, report['at'])
        assert historical['formats']['albums']['choices'] == 1
        record_property('future_event_identity', future)
        record_property('before_admission_report', before)
        record_property('admitted_report', admitted)
        record_property('parameter_revised_report', revised)
        record_property('future_context_replay', replay)
        record_property('corrected_report', corrected)
        record_property('historical_replay', historical)
        record_property('scheduled_phases', [before_phases, cached_phases, admitted_phases,
            revised_phases, phases, corrected_phases])


def test_delayed_visibility_never_leaks_later_choices_into_original_menu_predictions(
        file_backed_store, monkeypatch, record_property):
    class Candidate:
        def __init__(self):
            self.observed, self.predictions = [], []

        def predict(self, context, options):
            self.predictions.append(list(self.observed))
            return [option['id'] for option in options]

        def observe(self, event):
            self.observed.append(event['id'])

    store, clock = file_backed_store, [100.]
    monkeypatch.setattr(updatecheck, 'is_dev_install', lambda: True)
    account = store.accounts.upsert_account('Main', None, True)
    app = create_app(store, lambda: {account: FakeClient()},
                     now_fn=lambda: clock[0], background_work=False)
    options = [{'id': 'a', 'score': .9}, {'id': 'b', 'score': .8}]
    with TestClient(app, base_url='http://localhost') as http:
        old = choices.issue(store, 'albums', options, 100., context={'at': 100.},
                            opportunity_id='old', episode_id='same-visit')
        clock[0] = 110.
        new = choices.issue(store, 'albums', options, 110., context={'at': 110.},
                            opportunity_id='new', episode_id='same-visit')
        clock[0] = 120.
        respond(http, new, 'b', 'choice')
        clock[0] = 130.
        for option in ('a', 'b'):
            respond(http, old, option, 'visible')
        clock[0] = 140.
        respond(http, old, 'a', 'choice')
        eventually(lambda: not store.choice_capture.pending())
        clock[0] = 150.
        report, phases = scheduled_home(app, monkeypatch)
        assert report['formats']['albums']['choices'] == 2
        assert report['formats']['albums']['independent_episodes'] == 1
        interests = store.rec_proposals.get_proposals('choice_interests')
        candidate = Candidate()
        replay = app.state.ctx.work.run_worker('choices', choices.replay, store, clock[0], candidate)
        assert candidate.predictions == [[], []]
        assert replay['formats']['albums']['choices'] == 2
        assert replay['formats']['albums']['scored'] == 1
        clock[0] += 1
        choices.issue(store, 'albums', options, clock[0], context={}, opportunity_id='unseen')
        eventually(lambda: not store.choice_capture.pending())
        clock[0] += 1
        extended, extended_phases = scheduled_home(app, monkeypatch)
        assert extended['source_opportunities'] == 3
        assert store.rec_proposals.get_proposals('choice_interests') == interests
        record_property('initial_report', report)
        record_property('predictions_actual_observed_inputs', candidate.predictions)
        record_property('replay', replay)
        record_property('extra_unseen_report', extended)
        record_property('retained_interests', interests)
        record_property('scheduled_phases', [phases, extended_phases])


@pytest.mark.parametrize('selection', ['one', 'two', None])
def test_normal_http_choices_change_learning_and_expire_without_inventing_missing_outcomes(
        file_backed_store, monkeypatch, record_property, selection):
    store, clock = file_backed_store, [100.]
    monkeypatch.setattr(updatecheck, 'is_dev_install', lambda: True)
    account = store.accounts.upsert_account('Main', None, True)
    modes(store)
    opportunity = menu(store)
    app = create_app(store, lambda: {account: FakeClient()},
                     now_fn=lambda: clock[0], background_work=False)
    with TestClient(app, base_url='http://localhost') as http:
        for option in ('one', 'two'):
            clock[0] += 1
            respond(http, opportunity, option, 'visible')
        if selection:
            clock[0] += 1
            respond(http, opportunity, selection, 'choice')
            respond(http, opportunity, selection, 'choice')
        eventually(lambda: not store.choice_capture.pending())
        clock[0] += 1
        report, phases = scheduled_home(app, monkeypatch)
        rows = {row['mode_id']: row for row in report['bandit']['rows']}
        assert report['formats']['mixes']['choices'] == int(selection is not None)
        if selection is None:
            assert not rows
            assert not choice_bandit.stats(store, clock[0])
        else:
            chosen = 1 if selection == 'one' else 2
            alternative = 3 - chosen
            assert rows[chosen]['positive'] == rows[alternative]['negative'] == .25
            assert rows[chosen]['negative'] == rows[alternative]['positive'] == 0
            downstream = mode_eval.mode_bandit_stats(store, now=clock[0])
            assert downstream[chosen] == (.25, .25)
            expiry = report['bandit']['expires_at']
            assert expiry > clock[0]
            clock[0] = expiry - 30
            before_expiry, before_phases = scheduled_home(app, monkeypatch)
            assert before_expiry['bandit']['rows']
            assert before_expiry['refresh']['next_at'] == expiry
            clock[0] = expiry
            expired, expiry_phases = scheduled_home(app, monkeypatch)
            assert not expired['bandit']['rows']
            assert not mode_eval.mode_bandit_stats(store, now=expiry)
            assert any(event['kind'] == 'choice' for event in store.rec_ledger.evidence().records('response'))
            record_property('downstream_before_expiry', downstream)
            record_property('before_expiry_report', before_expiry)
            record_property('expired_report', expired)
            record_property('expiry_phases', {'before': before_phases, 'at': expiry_phases})
        record_property('controlled_selection', selection)
        record_property('initial_report', report)
        record_property('initial_phases', phases)


def test_second_store_responses_refresh_retained_learning_without_losing_past_truth(
        file_backed_store, monkeypatch, record_property):
    store, clock = file_backed_store, [100.]
    monkeypatch.setattr(updatecheck, 'is_dev_install', lambda: True)
    account = store.accounts.upsert_account('Main', None, True)
    app = create_app(store, lambda: {account: FakeClient()},
                     now_fn=lambda: clock[0], background_work=False)
    second = Store.open_current(store._db_path)
    try:
        with TestClient(app, base_url='http://localhost'):
            opportunity = choices.issue(store, 'albums', [{'id': 'a', 'score': 1.}],
                clock[0], context={}, opportunity_id='shared-menu')
            eventually(lambda: not store.choice_capture.pending())
            clock[0] = 110.
            initial, initial_phases = scheduled_home(app, monkeypatch)
            assert initial['formats']['albums']['choices'] == 0
            clock[0] = 111.
            assert choices.respond(second, opportunity, 'choice', clock[0], option_id='a')
            # A standalone Store has no application wake callback. Notify the
            # existing owner, then let its real scheduled journal project.
            # This checks cross-Store invalidation after projection, rather
            # than claiming automatic discovery of an external process write.
            store.choice_capture.wake()
            eventually(lambda: not second.choice_capture.pending())
            clock[0] = 112.
            chosen, chosen_phases = scheduled_home(app, monkeypatch)
            assert chosen['formats']['albums']['choices'] == 1
            assert store.rec_proposals.get_proposals('choice_interests')['contexts']
            clock[0] = 113.
            assert choices.respond(second, opportunity, 'withdraw', clock[0],
                details={'action_id': f'{opportunity}:choice:a'})
            store.choice_capture.wake()
            eventually(lambda: not second.choice_capture.pending())
            clock[0] = 114.
            corrected, corrected_phases = scheduled_home(app, monkeypatch)
            assert corrected['formats']['albums']['choices'] == 0
            assert not store.rec_proposals.get_proposals('choice_interests')['contexts']
            historical = app.state.ctx.work.run_worker('choices', choices.replay, store, 112.)
            assert historical['formats']['albums']['choices'] == 1
            record_property('initial_report', initial)
            record_property('chosen_report', chosen)
            record_property('corrected_report', corrected)
            record_property('historical_replay', historical)
            record_property('scheduled_phases', [initial_phases, chosen_phases, corrected_phases])
            record_property('notification_scope', 'Controlled owner wake after a standalone Store append; real journal projection, no manual drain')
    finally:
        second.conn.close()
