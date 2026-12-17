"""Experiment decisions over detached facts."""
from contextlib import nullcontext
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.rec import experiments, rec_params, scorecard
from yt_playlist.rec.scorecard_attribution import Attribution

pytestmark = pytest.mark.usefixtures('no_database')


def report():
    def arm(played, completion, skip):
        return dict(clusters=100, impressions=100,
                    assignment_provenance=dict(controlled=100, uncontrolled=0, legacy_cache=0),
                    cluster_ci95=dict(played=played, completion=completion, skip=skip))
    return dict(live={
        'cohort:ppr': arm([.8, .9], [.8, .9], [.0, .1]),
        'cohort:cosine': arm([.1, .2], [.1, .2], [.8, .9])})


def test_detached_decision_preserves_supplied_evidence_and_bounds_history():
    evidence, history = report(), [dict(at=i) for i in range(205)]
    original = deepcopy((evidence, history))
    rows, record = experiments.decision_values(evidence, history, 'promote', 'cohort', '  Measured gain  ', 300)
    assert (evidence, history) == original
    assert record['share'] == 1. and record['reason'] == 'Measured gain'
    assert record['live_evidence']['ppr'] == evidence['live']['cohort:ppr']
    persisted = dict(rows)
    assert persisted[rec_params.SETTING_PREFIX + 'ppr_ab_share'] == '1.0'
    saved = json.loads(persisted['ppr_experiment_decisions'])
    assert len(saved) == 200 and saved[0] == {'at': 6} and saved[-1] == record


@pytest.mark.parametrize('failure', ['power', 'missing-arm', 'uncontrolled', 'missing-control',
                                    'played', 'completion', 'skip', 'legacy'])
def test_uncertainty_and_assignment_limits_remain_visible_in_owner_decisions(failure):
    evidence = report()
    arm = evidence['live']['cohort:ppr']
    if failure == 'power':
        arm['clusters'] = 99
    elif failure == 'missing-arm':
        evidence['live'].pop('cohort:cosine')
    elif failure == 'uncontrolled':
        arm['assignment_provenance']['uncontrolled'] = 1
    elif failure == 'missing-control':
        arm['assignment_provenance']['controlled'] = 99
    elif failure in ('played', 'completion', 'skip'):
        arm['cluster_ci95'][failure] = [.0, 1.]
    else:
        arm['assignment_provenance']['legacy_cache'] = 1
    _, keep = experiments.decision_values(evidence, [], 'diversity', 'cohort', 'Variety', 300, share=.2)
    assert keep['share'] == .2 and keep['live_evidence']['ppr'] == arm
    if failure == 'missing-arm':
        assert 'no paired' in keep['basis']
    elif failure in ('uncontrolled', 'missing-control', 'legacy'):
        assert 'observational' in keep['basis']
    rows, record = experiments.decision_values(evidence, [], 'retire', 'cohort', 'Stop', 300)
    assert dict(rows)[rec_params.SETTING_PREFIX + 'ppr_ab_share'] == '0.0'
    assert record['decision'] == 'retire'


def experiment_inputs():
    rows = []
    for index, (controlled, probability) in enumerate(((True, .5), (True, True), (False, .5))):
        trace = dict(ranker='ppr', propensity=probability,
            experiment=dict(cohort='cohort', cluster='one', comparison_id=str(index),
                            ranker_controlled=controlled, ppr_policy={'algorithm': 'unknown-legacy-cache'}))
        rows.append(dict(id=index, served_at=100 + index, identity_key=f'key{index}',
                         surface='home', lane='wheelhouse', mode_id=1, provenance=trace))
    return rows, Attribution(rows, [], [dict(identity_key='key0', played_at=110, is_generated=0)], [], [], 86400)


def test_detached_experiment_provenance_does_not_treat_repeat_views_as_clusters():
    inputs = experiment_inputs()
    shadows = [dict(ranker='cosine', rows=1000, opportunities=1000)]
    result = scorecard.experiment_facts(inputs, shadows, 90, 200, 100000)
    arm = result['live']['cohort:ppr']
    assert arm['clusters'] == 1 and arm['impressions'] == 3 and 'powered' not in arm
    assert arm['played'] == 1
    assert arm['assignment_provenance'] == dict(controlled=1, uncontrolled=2, legacy_cache=3)
    assert result['counterfactual'] == shadows and result['counterfactual_outcomes'] is None


def test_report_query_captures_only_the_mature_interval_without_a_transaction():
    ledger = Mock(spec_set=['experiment_inputs'])
    ledger.experiment_inputs.return_value = experiment_inputs(), []
    result = scorecard.experiment_report(SimpleNamespace(rec_ledger=ledger), 90, 200, 100000)
    ledger.experiment_inputs.assert_called_once_with(90, 200, 200)
    assert result['mature_before'] == 200


@pytest.mark.parametrize('current', [False, True])
def test_decision_command_guards_report_history_and_allocation_together(current):
    settings = Mock(spec_set=['get_setting', 'publish_values'])
    settings.get_setting.side_effect = lambda key: '[]' if key == 'ppr_experiment_decisions' else '.5'
    ledger = Mock(spec_set=['experiment_inputs'])
    ledger.experiment_inputs.return_value = experiment_inputs(), []
    snapshot = SimpleNamespace(store=SimpleNamespace(settings=settings, rec_ledger=ledger))
    snapshot.publish_ordered = Mock(
        side_effect=lambda publish, *, validate_inputs=False: (publish() or True) if current else False)
    owner = SimpleNamespace(settings=settings, read_snapshot=lambda: nullcontext(snapshot))
    if current:
        result = experiments.decide(owner, 'retire', 'cohort', 'Stop', 100000)
        assert result['state'] == 'retired'
        assert settings.publish_values.call_args.args[0]['rec_param:ppr_ab_share'] == '0.0'
    else:
        with pytest.raises(ValueError, match='evidence or experiment settings changed'):
            experiments.decide(owner, 'retire', 'cohort', 'Stop', 100000)
        settings.publish_values.assert_not_called()
    assert call(rec_params.SETTING_PREFIX + 'ppr_ab_share') in settings.get_setting.call_args_list
