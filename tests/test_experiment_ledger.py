import pytest

from tests.prepared_fixture_support import prepared_template
from yt_playlist.rec import experiments, measurement, rec_params, scorecard
from tests.recommendation_support import seed_publication_subjects
from tests.test_taste_health import _client

_MISSING = object()


def _record(store, request, kind="live", ranker="cosine", at=100, cluster="1:1", key="song|band",
            controlled=_MISSING, video_id='v1', propensity=_MISSING, ppr_policy=_MISSING,
            historical_stamp=False):
    experiment = {"comparison_id": request.split(":")[0], "cohort": "c1", "cluster": cluster}
    if historical_stamp:
        experiment['candidate_fingerprint'] = 'historical-checksum'
    if controlled is not _MISSING:
        experiment['ranker_controlled'] = controlled
    if ppr_policy is not _MISSING:
        experiment['ppr_policy'] = ppr_policy
    store.rec_ledger.record_served_impressions(request, "home", [{
        "key": key, "rank": 1, "lane": "wheelhouse",
        "provenance": {"ranker": ranker, "policy_kind": kind,
                       "propensity": (.5 if kind == "live" else 0) if propensity is _MISSING else propensity,
                       "candidate": {"video_id": video_id},
                       "experiment": experiment},
    }], at)


@pytest.mark.parametrize('historical_stamp', [False, True], ids=['current', 'historical'])
def test_shadow_cannot_steal_actions_or_listening(store, historical_stamp):
    iid = store.accounts.upsert_account("main", None, True)
    _record(store, "pair:live", historical_stamp=historical_stamp)
    _record(store, "pair:shadow", "counterfactual", "ppr", at=110, historical_stamp=historical_stamp)
    store.history.import_play_events(iid, [("song|band", "v1", 120)])
    store.rec_ledger.record_recommendation_outcomes("save", "save", ["song|band"], 121)
    score = scorecard.recommendation_scorecard(store, 90, 130)
    assert score["impressions"] == score["played"] == score["save"] == 1
    assert set(score["by_ranker"]) == {"cosine"}
    report = scorecard.experiment_report(store, 90, 130, 100000)
    assert report["live"]["c1:cosine"]["played"] == 1
    assert report["counterfactual"] == [{"ranker": "ppr", "rows": 1, "opportunities": 1}]
    assert report["counterfactual_outcomes"] is None


def test_repeat_views_do_not_manufacture_independent_samples(store):
    for i in range(101):
        _record(store, str(i), at=100 + i)
    bucket = scorecard.experiment_report(store, 90, 300, 100000)["live"]["c1:cosine"]
    assert bucket["opportunities"] == 101
    assert bucket["clusters"] == 1
    assert "powered" not in bucket
    assert bucket["cluster_ci95"]["played"][1] > .7
    result = experiments.decide(store, "diversity", "c1", "More variety", 100000, share=.25)
    assert "no paired" in result["decision"]["basis"]
    assert experiments.lifecycle(store) == result


def test_pending_outcomes_are_not_promotion_evidence(store):
    _record(store, "new", at=1000)
    assert scorecard.experiment_report(store, 900, 1100, 1200)["live"] == {}


def test_retirement_is_explicit_and_disables_replay(store):
    assert experiments.lifecycle(store)["state"] == "live"
    result = experiments.decide(store, "retire", "c1", "Stop collecting", 100000)
    assert result["state"] == "retired"
    assert result["decision"]["share"] == 0
    assert "no paired" in result["decision"]["basis"]
    store.rec_proposals.discard_learned_outputs()
    assert experiments.lifecycle(store)["state"] == "retired"


def test_retention_prunes_old_offers_without_losing_current_outcomes(store):
    _record(store, "old:live")
    _record(store, "old:shadow", "counterfactual", "ppr")
    _record(store, "current:live", at=900, key="recent|band")
    store.rec_ledger.record_recommendation_outcomes(
        "recent-save", "save", ["recent|band"], 901, prune=False)
    before = scorecard.recommendation_scorecard(store, 800, 1000)
    assert before["impressions"] == before["save"] == 1
    store.rec_ledger.record_served_impressions("prune", "home", [], 1000, prune_before=500)
    assert store.rec_ledger.repository.impression_count() == 1
    assert store.rec_ledger.lane_impression_counts() == {"wheelhouse": 1}
    assert scorecard.recommendation_scorecard(store, 800, 1000) == before


def test_experiment_endpoints_validate_decisions(store):
    client = _client(store)
    response = client.get("/taste/experiments")
    assert response.status_code == 200 and response.json()["state"] == "live"
    for invalid in ("", "0", "1", "nan", "invalid"):
        assert client.post("/taste/experiments/decision", data={
            "decision": "diversity", "share": invalid, "reason": "test"}).status_code == 422
    assert client.post("/taste/experiments/decision", data={
        "decision": "diversity", "share": ".25", "reason": "Variety"}).json()["share"] == .25
    assert client.post("/taste/experiments/decision", data={
        "decision": "retire", "reason": ""}).status_code == 422
    assert client.post("/taste/experiments/decision", data={
        "decision": "retire", "reason": "Stop"}).json()["state"] == "retired"


@pytest.fixture
def mature_live_arms(store, mature_live_arms_template):
    return _mature_live_arms(store, mature_live_arms_template)


@pytest.fixture(scope='module')
def mature_live_arms_template(_pristine_current_schema):
    def seed(store):
        return _seed_mature_live_arms(store, episodes=range(1, 100))
    with prepared_template(_pristine_current_schema, seed) as template:
        yield template


def _mature_live_arms(store, template, **first_assignment):
    base = template.restore(store)
    assert _seed_mature_live_arms(store, episodes=range(1), **first_assignment) == base
    return base


def _seed_mature_live_arms(store, *, episodes=range(100), **first_assignment):
    base = 100 * 86400
    episodes = tuple(episodes)
    # Experiment attribution consumes admitted audio samples. Provider metadata
    # capture and artist inference have their own owners; build this complete
    # catalog input once, keeping actual impressions, plays and exits below.
    seed_publication_subjects(store, [
        {'key': f'{arm}{i}|band', 'video_id': f'{arm}{i}|band',
         'title': f'{arm}{i}', 'artist': 'band', 'duration_s': 200}
        for i in episodes for arm in ('ppr', 'cosine')])
    iid = store.accounts.upsert_account("main", None, True)
    store.playlists.set_playlist_group("PLGEN", "Generated")
    store.playlists.mark_generated_playlist('PLGEN')
    # Each served offer carries the assignment facts used by scorecards and
    # promotion decisions; there is no separate policy archive to prepare.
    for i in episodes:
        for arm in ("ppr", "cosine"):
            key, at = f"{arm}{i}|band", base + 100 + i * 10
            # Distinct video snapshots keep exit attribution independent of today's catalog.
            assignment = {'controlled': True}
            if i == 0 and arm == 'ppr':
                assignment.update(first_assignment)
            _record(store, f"{arm}{i}", ranker=arm, at=at, cluster=f"{i}:1", key=key,
                    video_id=key, **assignment)
            if arm == "ppr":
                store.history.record_play_event(iid, key, key, at + 1, playlist_ytm_id="PLGEN")
            store.player_events.record_player_event(iid, "track_exit", key, 190 if arm == "ppr" else 10,
                                      200, None, None, at + 2)
    return base


@pytest.mark.parametrize('controlled', [_MISSING, None, False, 1, 'true'],
                         ids=['missing', 'null', 'false', 'integer', 'string'])
def test_unknown_or_observational_assignment_is_identified_in_record(
        store, controlled, mature_live_arms_template):
    base = _mature_live_arms(store, mature_live_arms_template, controlled=controlled)
    now = base + 100000
    report = scorecard.experiment_report(store, now - 90 * 86400, now, now)
    assert all(report['live']['c1:' + arm]['clusters'] == 100 for arm in ('ppr', 'cosine'))
    assert report['live']['c1:ppr']['assignment_provenance'] == {
        'controlled': 99, 'uncontrolled': 1, 'legacy_cache': 0}
    result = experiments.decide(store, 'diversity', 'c1', 'Keep variety', now, share=.5)
    assert 'observational' in result['decision']['basis']
    assert rec_params.get_param(store, 'ppr_ab_share') == .5


@pytest.mark.parametrize('probability', [None, 0, 1, -.1, 1.1, True, '.5'])
def test_control_marker_without_valid_randomized_probability_is_observational(
        store, probability, mature_live_arms_template):
    base = _mature_live_arms(store, mature_live_arms_template, propensity=probability)
    result = experiments.decide(store, 'promote', 'c1', 'Operator choice', base + 100000)
    assert 'observational' in result['decision']['basis']


def test_decision_provenance_uses_only_actual_mature_report_arms(store, mature_live_arms):
    now = mature_live_arms + 100000
    # Legacy and observational rows outside the window, awaiting maturity, or
    # outside the analyzed live arms must not veto a valid controlled cohort.
    _record(store, 'old-legacy', at=100, ppr_policy={'algorithm': 'unknown-legacy-cache'})
    _record(store, 'pending', at=now - 10, controlled=False)
    _record(store, 'shadow', kind='counterfactual', ranker='ppr', at=now - 90000, controlled=False)
    _record(store, 'other-ranker', ranker='another', at=now - 90000, controlled=False)
    result = experiments.decide(store, 'promote', 'c1', 'Only analyzed evidence supports the decision', now)
    assert result['state'] == 'retained'
    assert result['decision']['live_evidence']['ppr']['assignment_provenance'] == {
        'controlled': 100, 'uncontrolled': 0, 'legacy_cache': 0}


def test_mature_legacy_cache_in_analyzed_arms_is_observational(store, mature_live_arms_template):
    base = _mature_live_arms(store, mature_live_arms_template, ppr_policy={'algorithm': 'unknown-legacy-cache'})
    result = experiments.decide(store, 'promote', 'c1', 'Operator choice', base + 100000)
    assert 'observational' in result['decision']['basis']
