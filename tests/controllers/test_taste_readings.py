"""Taste presentation captures recorded selections independently of group learning."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.controllers.taste_readings import TasteReadings

pytestmark = pytest.mark.usefixtures('no_database')


def test_unprepared_groups_return_empty_choices_with_recorded_selections():
    proposals = Mock()
    proposals.get_proposals.return_value = {'formats': {'mixes': {'choices': 33}, 'radio': {'choices': 101}},
                                             'patterns': {'mixes': {'lanes': []}}}
    analysis = Mock(spec_set=['group_prepared'])
    analysis.group_prepared.return_value = None
    readings = TasteReadings(queries=SimpleNamespace(proposals=proposals), analysis=analysis,
                             parameter=lambda name: 30, configuration=None)

    result = readings.mix_choices(1000)

    assert result == {
        'adaptive': False, 'rows': [], 'strongest': [], 'contrast': None,
        'offered': 0, 'picked': 0, 'window_days': 30,
        'selections': {'mixes': 33, 'radio': 101},
        'patterns': {'mixes': {'lanes': []}},
    }


def test_recorded_selections_do_not_depend_on_current_group_learning():
    proposals = Mock()
    proposals.get_proposals.return_value = {'formats': {'mixes': {'choices': 33}, 'radio': {'choices': 101}}}
    analysis = Mock(spec_set=['group_prepared', 'group_choices'])
    analysis.group_prepared.return_value = {'generation': 'changed-groups'}
    analysis.group_choices.return_value = {'rows': [], 'strongest': [], 'offered': 0, 'picked': 0}
    readings = TasteReadings(queries=SimpleNamespace(proposals=proposals), analysis=analysis,
                            parameter=None, configuration=None)

    result = readings.mix_choices(1000)

    assert result['selections'] == {'mixes': 33, 'radio': 101}
    proposals.get_proposals.assert_called_once_with('listening_choices')


def test_missing_activity_report_does_not_claim_no_recorded_choices():
    proposals = Mock()
    proposals.get_proposals.return_value = None
    analysis = Mock(spec_set=['group_prepared', 'group_choices'])
    analysis.group_prepared.return_value = {'generation': 'groups'}
    analysis.group_choices.return_value = {'rows': [], 'strongest': [], 'offered': 0, 'picked': 0}
    readings = TasteReadings(queries=SimpleNamespace(proposals=proposals), analysis=analysis,
                            parameter=None, configuration=None)

    assert readings.mix_choices(1000)['selections'] is None
