"""Complete Taste queries and changes over narrow ports, without SQLite or a web app."""
import copy
import json
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.controllers.taste import COMPARISON_SETTING, Taste, comparison_rows
from yt_playlist.controllers.taste_queries import TasteQueries, _family_label
from yt_playlist.util import genre_catalog

pytestmark = pytest.mark.usefixtures('no_database')


def query():
    ports = SimpleNamespace(
        model=Mock(spec_set=['get_weights', 'baseline_weights', 'get_session_weights', 'rec_vectors_count',
                             'list_dislikes', 'feedback_summary']),
        tracks=Mock(spec_set=['tracks_total', 'genre_distribution', 'tracks_by_keys']),
        discovery=Mock(spec_set=['discovered_tracks_by_keys']), proposals=Mock(spec_set=['get_proposals']),
        modes=Mock(spec_set=['list_modes']), evidence=Mock(spec_set=['rec_baskets', 'eligible_keys']),
        coverage=Mock(spec_set=['scope_coverage']),
        history=Mock(spec_set=['spotify_history_stats']), settings=Mock(spec_set=['get_setting']),
        readings=Mock(spec_set=['mix_choices', 'overview', 'group_view', 'groups_published', 'group_progress',
            'engine', 'maintenance', 'selection', 'autotune', 'album_feedback', 'transparency',
            'vibe_training', 'vibe_accuracy', 'liked_landscape', 'eclecticism']),
        breadth=Mock(), ranked=Mock(), tuning=Mock())
    controller = TasteQueries(ports.model, ports.tracks, ports.discovery, ports.proposals, ports.modes,
        ports.evidence, ports.history, ports.settings, coverage=ports.coverage,
        readings=ports.readings, parameter=lambda name: 30.,
        breadth=ports.breadth, ranked=ports.ranked, tuning=ports.tuning)
    return controller, ports


def test_overview_only_acquires_visible_facts_and_reuses_choice_profiles():
    controller, ports = query()
    ports.coverage.scope_coverage.return_value = {'library': {'total': 10, 'genre': 4, 'modeled': 8}}
    ports.readings.mix_choices.return_value = {'rows': [{'mode_id': 7, 'profile': 'captured'}]}
    result = controller.panel('overview', 100)
    assert result['coverage'] == .4 and result['vectors'] == 8
    ports.readings.overview.assert_called_once_with(100, profiles={7: 'captured'})
    assert [entry[0] for entry in ports.readings.mock_calls] == ['mix_choices', 'overview']
    assert not ports.modes.mock_calls and not ports.evidence.mock_calls and not ports.ranked.mock_calls


def test_health_joins_kpis_and_selection_without_loading_listening_models():
    controller, ports = query()
    ports.coverage.scope_coverage.return_value = {'library': {'total': 0, 'genre': 0, 'modeled': 0},
                                                   'unmodeled_keys': set()}
    ports.evidence.eligible_keys.return_value = set()
    ports.evidence.rec_baskets.return_value = ['basket']
    ports.readings.engine.return_value = {'dimensions': 64}
    ports.readings.maintenance.return_value = {'state': 'ready'}
    result = controller.panel('health', 100)
    assert result['coverage'] == 0 and result['dimensions'] == 64 and result['baskets'] == 1
    ports.breadth.assert_not_called()
    ports.readings.liked_landscape.assert_not_called()
    ports.readings.eclecticism.assert_not_called()
    ports.readings.selection.assert_called_once_with(100, limit=6)
    ports.readings.vibe_training.assert_not_called()
    assert not ports.model.mock_calls and not ports.modes.mock_calls
    ports.readings.transparency.assert_not_called()
    ports.readings.mix_choices.assert_not_called()


@pytest.mark.parametrize('groups', [None, [], [
    {'group_id': 'jazz', 'name': 'Jazz', 'size': 3},
    {'group_id': 'empty', 'name': 'Empty', 'size': 0},
    {'group_id': 'hidden', 'name': 'Hidden', 'size': 100, 'display': False},
    {'group_id': 'house', 'name': 'House', 'size': 1},
]])
def test_group_library_chart_uses_the_table_counts_without_loading_listening_models(groups):
    controller, ports = query()
    ports.readings.group_view.return_value = {'groups': groups} if groups is not None else None
    result = controller.panel('groups', 100)
    assert result['library_groups'] == ([
        {'mode_id': 'hidden', 'label': 'Hidden', 'share': 100 / 104, 'color_idx': 0},
        {'mode_id': 'jazz', 'label': 'Jazz', 'share': 3 / 104, 'color_idx': 1},
        {'mode_id': 'house', 'label': 'House', 'share': 1 / 104, 'color_idx': 2},
    ] if groups else [])
    if groups is not None:
        assert result['grouping']['groups'] == [group for group in groups if group['size'] > 0]
    assert ports.readings.mock_calls == [call.group_view(), call.group_progress()]
    assert not ports.model.mock_calls and not ports.modes.mock_calls and not ports.tracks.mock_calls


def test_group_library_chart_preserves_every_group_as_its_own_segment():
    controller, ports = query()
    groups = [{'group_id': f'g-{index}', 'name': f'Group {index}', 'size': 30 - index,
               'display': False} for index in range(25)]
    ports.readings.group_view.return_value = {'groups': groups}
    result = controller.panel('groups', 100)['library_groups']
    assert len(result) == 25
    assert result[0]['label'] == 'Group 0'
    assert result[-1]['label'] == 'Group 24'
    assert all(row['mode_id'] == f'g-{index}' for index, row in enumerate(result))
    assert sum(row['share'] for row in result) == pytest.approx(1)


def test_health_explains_each_unmodeled_recording_once():
    controller, ports = query()
    ports.coverage.scope_coverage.return_value = {
        'library': {'total': 5, 'genre': 2, 'modeled': 2},
        'unmodeled_keys': {'excluded', 'ungrouped', 'waiting'}}
    ports.evidence.eligible_keys.return_value = {'ungrouped', 'waiting'}
    ports.evidence.rec_baskets.return_value = [['waiting', 'modeled']]
    ports.readings.engine.return_value = {'vectors': 99}
    result = controller.model_status()
    assert result['vectors'] == 2
    assert result['model_gap'] == {'excluded': 1, 'no_group': 1, 'awaiting_model': 1}
    assert result['unmodeled'] == 3
    assert result['tagged'] == 2 and result['tracks_total'] == 5


def test_vibes_reads_training_coverage_and_stored_accuracy():
    controller, ports = query()
    ports.readings.vibe_training.return_value = [{'label': 'Relax'}]
    ports.readings.vibe_accuracy.return_value = [{'key': 'relax', 'generations': []}]
    assert controller.panel('vibes', 100) == {'vibe_training': [{'label': 'Relax'}],
        'vibe_accuracy': [{'key': 'relax', 'generations': []}]}
    assert ports.readings.mock_calls == [call.vibe_training(), call.vibe_accuracy()]


@pytest.mark.parametrize('adaptive', [False, True])
def test_profile_bounds_metadata_to_representatives_and_skips_legacy_modes_when_adaptive(adaptive):
    controller, ports = query()
    ports.readings.groups_published.return_value = adaptive
    ports.modes.list_modes.return_value = [{'label': 'Jazz', 'size': 20, 'first_seen': 90,
                                           'rep_keys': ['known', 'unknown']}]
    ports.tracks.tracks_by_keys.return_value = {'known': {'title': 'Known'}}
    result = controller.panel('profile', 100)
    ports.readings.liked_landscape.assert_called_once_with(100)
    ports.readings.eclecticism.assert_called_once_with(100)
    assert result['eclecticism'] is ports.readings.eclecticism.return_value
    if adaptive:
        assert result['modes'] == [] and not ports.modes.mock_calls and not ports.tracks.mock_calls
    else:
        assert result['modes'] == [{'label': 'Jazz', 'size': 20, 'fresh': True, 'tracks': [{'title': 'Known'}]}]
        ports.tracks.tracks_by_keys.assert_called_once_with(['known', 'unknown'])


def test_feedback_hydrates_only_missing_library_rows_and_keeps_unknown_and_expired_bans():
    controller, ports = query()
    ports.model.list_dislikes.return_value = [{'item_key': 'known|Artist', 'until': 99},
                                              {'item_key': 'missing|', 'until': None}]
    ports.model.feedback_summary.return_value = {'like': 3, 'play_grad': 7}
    ports.tracks.tracks_by_keys.return_value = {'known|Artist': {'title': 'Library title'}}
    ports.discovery.discovered_tracks_by_keys.return_value = {}
    result = controller.panel('feedback', 100)
    assert result['feedback'] == {'like': 3}
    assert result['bans'][0]['title'] == 'Library title' and result['bans'][0]['until'] == 99
    assert result['bans'][1]['artist'] == 'Unknown artist' and result['bans'][1]['until'] is None
    ports.discovery.discovered_tracks_by_keys.assert_called_once_with(['missing|'])
    ports.readings.album_feedback.assert_called_once_with()


def test_recommendations_distinguish_session_steering_from_listening_share_and_saved_exclusion():
    controller, ports = query()
    ports.breadth.return_value = {'families': {'jazz': .7, 'rock': .3}}
    ports.model.baseline_weights.return_value = {'genre:jazz': 1.5, 'genre:rock': 0.}
    ports.model.get_session_weights.return_value = {'genre:jazz': 1.1, 'genre:rock': 2.}
    ports.readings.groups_published.return_value = True
    result = controller.recommendations(2 * 86400)
    assert result['genres'] == [
        {'family': 'jazz', 'label': 'Jazz', 'share': .7, 'choice': 'less', 'excluded': False, 'saved_exclusion': False},
        {'family': 'rock', 'label': 'Rock', 'share': .3, 'choice': 'usual', 'excluded': True, 'saved_exclusion': True},
    ]
    assert result['controls']['adaptive'] is True
    ports.tuning.assert_called_once_with(2 * 86400)


def test_genre_labels_translate_catalog_families_and_unmapped_saved_keys():
    labels = genre_catalog.family_labels()
    assert _family_label('rock-indie', labels) == 'Indie & Alternative Rock'
    assert _family_label('world-latin', labels) == 'World & Latin'
    assert _family_label('other:psychedelic', labels) == 'Psychedelic'


@pytest.mark.parametrize('raw', [None, 'invalid', '{}', '[{}]'])
def test_absent_or_invalid_baseline_does_not_acquire_current_ranking(raw):
    controller, ports = query()
    ports.settings.get_setting.return_value = raw
    assert controller.comparison(100) == {'comparison': None}
    assert not ports.ranked.mock_calls and not ports.model.mock_calls


def ranked_row(key, *, rank=1, lane='explore', weight=1., cohort=True):
    return {'key': key, 'rank': rank, 'score': .5, 'trace': {'durable': .2}, 'lane': lane,
            'lane_weight': weight, 'in_cohort': cohort, 'title': key}


def test_baseline_command_captures_compact_identity_then_query_includes_exact_saved_cohort():
    settings = Mock(spec_set=['set_setting', 'get_setting'])
    ranked = Mock(return_value=[ranked_row('saved|Artist')])
    command = Taste(settings, None, ranked=ranked)
    command.capture_baseline(100)
    name, encoded = settings.set_setting.call_args.args
    assert name == COMPARISON_SETTING
    baseline = json.loads(encoded)
    assert set(baseline[0]) == {'key', 'rank', 'score', 'trace', 'lane', 'lane_weight'}
    assert baseline[0]['key'] == 'saved|Artist'
    controller, ports = query()
    ports.settings.get_setting.return_value = encoded
    ports.ranked.return_value = [ranked_row('saved|Artist')]
    ports.model.get_weights.return_value = {}
    result = controller.comparison(101)
    ports.ranked.assert_called_once_with(101, ['saved|Artist'])
    assert result['comparison'][0]['status'] == 'stayed'
    assert result['comparison'][0]['rank_delta'] == 0


def test_detached_comparison_keeps_entries_exits_lane_fallback_and_trace_deltas():
    baseline = [ranked_row('old', rank=2, weight=1.), ranked_row('stays', rank=3)]
    current = [ranked_row('new'), ranked_row('old', rank=None, lane='', weight=None, cohort=False),
               {**ranked_row('stays', rank=2), 'score': .8, 'trace': {'durable': .6, 'axes': {'genre': 1.2}}}]
    captured = copy.deepcopy(current)
    result = comparison_rows(baseline, current, {'lane:explore': 1.4})
    assert [row['status'] for row in result] == ['entered', 'exited', 'stayed']
    assert result[1]['lane_weight'] == 1.4 and result[1]['rank_delta'] is None
    assert result[2]['rank_delta'] == 1 and result[2]['score_delta'] == pytest.approx(.3)
    assert result[2]['changes'][0]['label'] == 'Saved taste match'
    assert current == captured


def test_feedback_and_selection_commands_preserve_effects_and_reject_unsafe_transitions():
    model = Mock(spec_set=['clear_feedback', 'unban'])
    selection = Mock(spec_set=['active_run_id', 'request_restore', 'request_pause', 'restore_pending', 'request_resume'])
    command = Taste(None, model, selection=selection)
    command.clear_feedback()
    command.unban('key', 100)
    assert model.mock_calls == [call.clear_feedback(), call.unban('key', 100)]
    selection.active_run_id.return_value = None
    with pytest.raises(ValueError, match='no model selection'):
        command.restore_selection()
    selection.request_restore.assert_not_called()
    selection.active_run_id.return_value = '7'
    command.restore_selection()
    selection.request_restore.assert_called_once_with('7')
    command.pause_selection()
    selection.request_pause.assert_called_once_with()
    selection.restore_pending.return_value = True
    with pytest.raises(ValueError, match='finish restoring'):
        command.resume_selection()
    selection.request_resume.assert_not_called()
    selection.restore_pending.return_value = False
    command.resume_selection()
    selection.request_resume.assert_called_once_with()
