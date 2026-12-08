import pytest

from yt_playlist.composition import playback_feedback
from yt_playlist.composition.store import Store
from yt_playlist.rec import choice_evidence as choices


def offer(store, identity="menu", episode="episode", now=100):
    return choices.issue(store, "albums", [{"id": "a", "score": .9}, {"id": "b", "score": .8}],
                         now, context={"layers": ["now", "session", "recent", "saved"]},
                         opportunity_id=identity, episode_id=episode)


def project_observations(store):
    while store.playback_feedback.pending():
        assert playback_feedback.drain(store) > 0


def test_mix_menu_publication_owns_the_serving_connection(store, monkeypatch):
    from yt_playlist.repos import mix_choices

    observed = []
    original = mix_choices.insert_menu

    def insert_menu(connection, plan):
        observed.append((connection is store.conn, store._lock.held_by_current_thread, connection.in_transaction))
        return original(connection, plan)

    monkeypatch.setattr(mix_choices, 'insert_menu', insert_menu)
    identity = choices.issue(store, 'mixes', [
        {'id': 'comfort', 'label': 'Comfort listening', 'intent': 'comfort', 'genres': ['jazz']}],
        100, context={}, opportunity_id='serving-guard')

    assert identity == 'serving-guard'
    assert observed == []
    project_observations(store)
    assert observed == [(True, True, True)]
    assert choices.opportunity(store, identity)['options'][0]['descriptor_id']


def test_actual_visibility_controls_prediction_denominator_and_actions_are_distinct(store):
    oid = offer(store)
    choices.respond(store, oid, "visible", 101, visible=["b"])
    choices.respond(store, oid, "open", 102, option_id="b")
    choices.respond(store, oid, "choice", 103, option_id="b")
    choices.respond(store, oid, "start", 104, option_id="b")
    assert choices.respond(store, oid, "start", 105, option_id="b")
    project_observations(store)
    report = choices.compile_report(store, 106)
    row = report["formats"]["albums"]
    assert (row["offered"], row["visible"], row["choices"], row["starts"], row["saves"]) == (1, 1, 1, 1, 0)
    assert row["top_choice_rate"] == 1  # The higher-scored hidden album was never exposed.
    assert report["promotion_supported"] is False
    assert store.rec_proposals.get_proposals("listening_choices")["watermark"] == report["watermark"]


def test_reruns_correlated_choices_and_withdrawals_do_not_multiply_evidence(store):
    for index in range(2):
        oid = offer(store, identity=f"menu{index}")
        choices.respond(store, oid, "choice", 102 + index, option_id="a")
    project_observations(store)
    first = choices.compile_report(store, 110)
    again = choices.compile_report(store, 120)
    assert first["watermark"] == again["watermark"]
    assert again["formats"]["albums"]["choices"] == 2
    assert again["formats"]["albums"]["independent_episodes"] == 1
    assert again["formats"]["albums"]["predicted_choices"] == 0  # No browser visibility.
    choices.respond(store, "menu0", "withdraw", 121, details={"action_id": "menu0:choice:a"})
    project_observations(store)
    assert choices.compile_report(store, 122)["formats"]["albums"]["choices"] == 1
    assert choices.compile_report(store, 110)["formats"]["albums"]["choices"] == 2


def test_unknown_menus_wrong_options_and_chronology_are_not_invented(store):
    assert not choices.respond(store, "missing", "choice", 100, option_id="a")
    oid = offer(store)
    for kwargs in ({"option_id": "wrong"}, {"visible": ["wrong"]}, {}):
        with pytest.raises(ValueError):
            choices.respond(store, oid, "choice", 101, **kwargs)
    with pytest.raises(ValueError):
        choices.respond(store, oid, "choice", 99, option_id="a")
    project_observations(store)
    assert choices.compile_report(store, 99)["source_opportunities"] == 0


def test_mix_playback_resolves_recipe_from_exact_external_queue(store):
    iid = store.accounts.upsert_account("main", None, True)
    pid = store.playlists.upsert_playlist(iid, "PL-generated", "Generated mix", 1, "h", 1)
    oid = choices.issue(store, "mixes", [{"id": "comfort", "tracks": []}], 100,
                        context={}, opportunity_id="mix")
    store.playlist_recipes.set_recipe("PL-generated", {"opportunity_id": oid,
                                                      "option_id": "comfort"}, now=101)
    choices.record_playback(store, {"playlist": "PL-other", "videoId": "same-song"}, 102)
    project_observations(store)
    assert not store.rec_ledger.evidence().records("response")
    choices.record_playback(store, {"playlist": "PL-generated", "videoId": "same-song"}, 103)
    choices.record_playback(store, {"playlist": "PL-generated", "videoId": "same-song"}, 104)
    project_observations(store)
    events = store.rec_ledger.evidence().records("response")
    assert {row["kind"] for row in events} == {"start", "experience"}
    assert len(events) == 2
    assert all(row["details"]["playlist_id"] == pid for row in events)


def test_daily_replay_predicts_before_observing_and_reuses_independent_units(store):
    class Candidate:
        def __init__(self):
            self.observed = []
            self.predictions = []

        def predict(self, context, options):
            self.predictions.append(list(self.observed))
            return [option["id"] for option in options]

        def observe(self, event):
            self.observed.append(event["id"])

    for index in range(3):
        oid = offer(store, identity=f"menu{index}", now=100 + index * 10)
        choices.respond(store, oid, "visible", 101 + index * 10, visible=["a", "b"])
        choices.respond(store, oid, "choice", 102 + index * 10, option_id="a")
    project_observations(store)
    candidate = Candidate()
    replay = choices.replay(store, 130, candidate)
    assert candidate.predictions[0] == []
    assert candidate.predictions[1] == ["menu0:visible:", "menu0:choice:a"]
    row = replay["formats"]["albums"]
    assert row["scored"] == 3 and row["episode_days"] == 1
    assert row["interval95"] is None  # Three decisions in one episode are not three trials.
    first = choices.daily(store, 130)
    assert choices.daily_due(store, 130 + 86399) is False
    assert choices.daily_due(store, 130 + 86400)
    assert choices.daily(store, 140)["source_ids"] == first["source_ids"]
    assert len(store.rec_ledger.evidence().records("report")) == 1


def test_future_context_is_excluded_and_correction_revises_replay(store):
    oid = choices.issue(store, "albums", [{"id": "a", "score": 1}], 100,
                        context={"at": 200}, opportunity_id="future")
    choices.respond(store, oid, "visible", 101, visible=["a"])
    choices.respond(store, oid, "choice", 102, option_id="a")
    project_observations(store)
    row = choices.replay(store, 110)["formats"]["albums"]
    assert row["future_context"] == 1 and row["scored"] == 0
    choices.respond(store, oid, "withdraw", 120, details={"action_id": "future:choice:a"})
    project_observations(store)
    assert choices.replay(store, 121)["formats"]["albums"]["choices"] == 0
    assert choices.replay(store, 110)["formats"]["albums"]["choices"] == 1


def test_delayed_open_cannot_leak_intervening_responses_into_prediction(store):
    class Candidate:
        def __init__(self):
            self.observed = []
            self.predictions = []

        def predict(self, context, options):
            self.predictions.append(list(self.observed))
            return [option["id"] for option in options]

        def observe(self, event):
            self.observed.append(event["id"])

    old = offer(store, identity="old", now=100)
    new = offer(store, identity="new", now=110)
    choices.respond(store, new, "choice", 120, option_id="b")
    choices.respond(store, old, "visible", 130, visible=["a", "b"])
    choices.respond(store, old, "choice", 140, option_id="a")
    project_observations(store)
    candidate = Candidate()
    choices.replay(store, 150, candidate)
    assert candidate.predictions == [[], []]


def test_prepared_context_reference_survives_maintenance_and_issues_exact_capture(store):
    context = {'at': 100, 'layers': {'saved': {'centroids': [[1, 0]]}},
               'policy': {'version': 1, 'basis': 'x' * 70000}}
    reference = choices.freeze_context(store, context)
    assert set(reference) == {'artifact'}
    store.rec_proposals.put_proposals('album_prepared', {'context': reference}, 100)
    # Maintenance must keep a prepared capture even before its first exposure.
    choices.daily(store, 10 ** 12)
    assert choices.resolve_context(store, reference) == context
    changed = choices.freeze_context(store, {**context, 'at': 101})
    assert changed != reference
    artifacts = store.rec_ledger.evidence().records('artifact')
    assert len(artifacts) == 3  # Two small manifests share one large basis component.
    radio = {'tuning': {'theme': .5}}
    oid = choices.issue(store, 'radio', [{'id': 'branch', 'score': 1}], 101,
        context={**reference, 'radio': radio})
    project_observations(store)
    ledger = store.rec_ledger.evidence()
    capture = choices.resolve_context(store, {'artifact': ledger.get('opportunity', oid)['context']})
    assert capture == {**context, 'radio': radio}


def test_unchanged_home_retry_skips_inventory_and_preserves_memo_dependencies(store, monkeypatch):
    from yt_playlist.core.evidence_ledger import EvidenceLedger
    oid = offer(store)
    choices.respond(store, oid, 'choice', 102, option_id='a')
    project_observations(store)
    report = choices.refresh_report(store, 110)
    projection = store.rec_proposals.get_proposals('choice_interests')
    prepared = []

    def cached_input():
        with store.read_snapshot() as snapshot:
            def read():
                prepared.append(True)
                return snapshot.store.rec_proposals.get_proposals('choice_interests')
            return snapshot.store.memoized_read('album-choice-input', read)

    assert cached_input() == projection
    with monkeypatch.context() as patch:
        patch.setattr(EvidenceLedger, 'records', lambda *args: pytest.fail('Unchanged retry inventoried evidence'))
        assert choices.refresh_report(store, 140) == report
    # A scheduled decay refresh may update reporting, but not unchanged taste inputs.
    later = choices.refresh_report(store, report['refresh']['next_at'])
    assert later['at'] > report['at']
    assert cached_input() == projection
    assert prepared == [True]


def test_home_storage_inventory_belongs_to_daily_maintenance(store, monkeypatch):
    import logging
    from types import SimpleNamespace
    from yt_playlist.rec.worker_tasks import ServingTasks
    stages = []

    def stage(name, target, *args, **kwargs):
        stages.append(target)
        if target is choices.refresh_report:
            return target(*args, **kwargs)

    ctx = SimpleNamespace(store=store, now_fn=lambda: 110, client_provider=lambda: {},
                          logger=logging.getLogger(__name__))
    assert ServingTasks(ctx, stage).home()
    assert choices.refresh_report in stages and choices.maintain_storage not in stages
    assert choices.prepare_context not in stages


def test_new_and_withdrawn_evidence_from_another_store_refreshes_projection(tmp_path, consumer_store):
    path = tmp_path / 'shared.db'
    first, second = consumer_store(path), Store(path)
    try:
        second.init_schema()
        oid = offer(first)
        project_observations(first)
        choices.refresh_report(first, 110)
        choices.respond(second, oid, 'choice', 111, option_id='a')
        project_observations(second)
        assert choices.refresh_report(first, 112)['formats']['albums']['choices'] == 1
        assert first.rec_proposals.get_proposals('choice_interests')['contexts']
        choices.respond(second, oid, 'withdraw', 113, details={'action_id': f'{oid}:choice:a'})
        project_observations(second)
        assert choices.refresh_report(first, 114)['formats']['albums']['choices'] == 0
        assert not first.rec_proposals.get_proposals('choice_interests')['contexts']
    finally:
        first.conn.close()
        second.conn.close()


def test_projection_deadlines_admit_future_evidence_and_parameter_changes(store):
    from yt_playlist.rec import rec_params
    offer(store, now=200)
    project_observations(store)
    before = choices.refresh_report(store, 100)
    assert before['source_opportunities'] == 0 and before['refresh']['next_at'] == 200
    assert choices.refresh_report(store, 199) == before
    assert choices.refresh_report(store, 200)['source_opportunities'] == 1
    rec_params.set_param(store, 'choice_halflife_d', 14)
    assert choices.refresh_report(store, 201)['home_format']['half_life_days'] == 14
    # An explicit past-cutoff diagnostic must not reuse a future report.
    assert choices.refresh_report(store, 100)['source_opportunities'] == 0


def test_bandit_expiry_preempts_periodic_refresh_and_group_changes_refresh_immediately(store):
    from tests.group_support import publish_keyed
    from tests.recommendation_support import seed_publication_subjects
    from yt_playlist.rec import rec_params

    tracks = [dict(key=key, title=key, artist='Artist', video_id=f'v-{key}', genre=genre)
              for key, genre in (('jazz-1', 'Jazz'), ('jazz-2', 'Jazz'),
                                 ('house-1', 'House'), ('house-2', 'House'))]
    seed_publication_subjects(store, tracks)
    groups = publish_keyed(store, [('Jazz', ['jazz-1', 'jazz-2'], .1), ('House', ['house-1', 'house-2'], .9)], now=1)
    group_ids = list(dict.fromkeys(groups.values()))
    oid = choices.issue(store, 'mixes', [
        {'id': f'group:{group_ids[0]}', 'group_id': group_ids[0], 'genres': ['Jazz']},
        {'id': f'group:{group_ids[1]}', 'group_id': group_ids[1], 'genres': ['House']}],
        100, context={'at': 100})
    choices.respond(store, oid, 'visible', 101, visible=[f'group:{group_ids[0]}', f'group:{group_ids[1]}'])
    choices.respond(store, oid, 'choice', 102, option_id=f'group:{group_ids[0]}')
    project_observations(store)
    choices.refresh_report(store, 103)
    bandit = store.rec_proposals.get_proposals('group_choice_bandit')
    assert bandit and bandit['picked'] == 1
    expiry = bandit['expires_at']
    assert expiry == 100 + rec_params.get_param(store, 'bandit_window_d') * 86400
    near_expiry = choices.refresh_report(store, expiry - 30)
    assert store.rec_proposals.get_proposals('group_choice_bandit')['picked'] == 1
    assert near_expiry['refresh']['next_at'] == expiry
    choices.refresh_report(store, expiry)
    assert store.rec_proposals.get_proposals('group_choice_bandit')['picked'] == 0
    before_change = choices.refresh_report(store, 104)
    member_groups = [row[0] for row in store.conn.execute(
        'SELECT DISTINCT group_id FROM group_members WHERE group_id IS NOT NULL ORDER BY group_id').fetchall()]
    current_group = store.conn.execute(
        "SELECT group_id FROM group_members WHERE recording_id=(SELECT id FROM recordings WHERE identity_key='jazz-2')").fetchone()[0]
    other_group = next(gid for gid in member_groups if gid != current_group)
    with store.conn:
        store.conn.execute(
            "UPDATE group_members SET group_id=? WHERE recording_id=(SELECT id FROM recordings WHERE identity_key='jazz-2')",
            (other_group,))
    after_change = choices.refresh_report(store, 105)
    assert after_change['refresh']['inputs'] != before_change['refresh']['inputs']
    assert after_change['at'] == 105


def test_unrelated_visibility_does_not_republish_effectively_unchanged_interest(store):
    oid = offer(store)
    choices.respond(store, oid, 'choice', 102, option_id='a')
    project_observations(store)
    choices.refresh_report(store, 110)
    original = store.rec_proposals.get_proposals('choice_interests')
    offer(store, identity='unseen', now=111)
    project_observations(store)
    report = choices.refresh_report(store, 112)
    assert report['source_opportunities'] == 2
    assert store.rec_proposals.get_proposals('choice_interests') == original
