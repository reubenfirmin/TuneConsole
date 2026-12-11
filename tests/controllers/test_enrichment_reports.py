from unittest.mock import Mock, create_autospec
import json

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.controllers.enrichment_reports import EnrichmentReports
from yt_playlist.core.metadata_contract import ALTERNATIVE_SECONDS
from yt_playlist.repos.enrichment_reports import EnrichmentReportsRepo

pytestmark = pytest.mark.usefixtures('no_database')


@pytest.fixture
def reports():
    repository = create_autospec(EnrichmentReportsRepo, instance=True, spec_set=True)
    repository.memoized_history.side_effect = lambda _key, calculate: calculate(repository)
    read_document = Mock(side_effect=AssertionError('Unexpected file read'))
    return EnrichmentReports(repository, read_document, now_fn=lambda: 1000000)


def completed(provider, recording, *, genre=None, offered=True):
    """Current durable summary; provider detail is independently tested below."""
    return {'provider': provider, 'provider_id': None, 'recording_id': recording,
            'status': 'found' if offered else 'no_match', 'at': 0,
            'outcomes': json.dumps([[0, offered, genre]])}


def test_provider_rates_count_checks_and_credit_only_the_selected_provider(reports):
    reports.repository.provider_outcome_facts.return_value = {
        'runtime': False,
        'tracks': {1: {'id': 1, 'recording_id': 10, 'genre': 'Rock', 'bpm': 120},
                   2: {'id': 2, 'recording_id': 20, 'genre': 'Jazz'}},
        'sources': {(10, None, 'genre'): 'one', (20, None, 'genre'): 'user'},
        'states': [
            completed('one', 10, genre='Rock'),
            completed('one', 20, genre='Jazz'),
            completed('one', 30, offered=False),
            completed('two', 10, genre='Rock'),
        ]}
    ledger = reports.provider_outcomes()
    assert ledger['total'] == 2
    assert [(row['provider'], row['checked'], row['offered'], row['used'], row['offer_pct'], row['win_pct'])
            for row in ledger['providers']] == [('one', 3, 2, 1, 66.7, 100.), ('two', 1, 1, 0, 100., 0.)]
    assert ledger['accounting'] == {'provider': 1, 'manual': 1, 'retained': 0}
    reports.read_document.assert_not_called()


@pytest.mark.parametrize('win_counts', [(1, 1, 1), (1, 2, 4), (10, 0, 0)])
def test_win_shares_use_all_winners_and_display_a_total_of_100(reports, win_counts):
    facts = {'runtime': False, 'tracks': {}, 'sources': {}, 'states': []}
    recording = 0
    for provider, count in zip(('one', 'two', 'three'), win_counts):
        for _ in range(count):
            recording += 1
            facts['tracks'][recording] = {'id': recording, 'recording_id': recording, 'genre': 'Rock'}
            facts['sources'][recording, None, 'genre'] = provider
            facts['states'].append(completed(provider, recording, genre='Rock'))
        # Unsuccessful checks change offer rates, but never dilute win shares.
        facts['states'].append(completed(provider, 100, offered=False))
    reports.repository.provider_outcome_facts.return_value = facts
    rows = {row['provider']: row for row in reports.provider_outcomes()['providers']}
    assert sum(round(row['win_pct'] * 10) for row in rows.values()) == 1000
    for provider, count in zip(('one', 'two', 'three'), win_counts):
        assert rows[provider]['used'] == count
        assert rows[provider]['win_pct'] == pytest.approx(100 * count / sum(win_counts), abs=.1)


def test_only_the_selected_genre_provider_wins_for_one_recording(reports):
    reports.repository.provider_outcome_facts.return_value = {
        'runtime': False, 'tracks': {1: {'id': 1, 'recording_id': 10, 'genre': 'Rock', 'bpm': 120}},
        'sources': {(10, None, 'genre'): 'one', (10, None, 'bpm'): 'two'},
        'states': [
            completed('one', 10, genre='Rock'),
            completed('two', 10, genre='Rock')]}
    rows = reports.provider_outcomes()['providers']
    assert [(row['offered'], row['used'], row['win_pct']) for row in rows] == [
        (1, 1, 100.), (1, 0, 0.)]


@pytest.mark.parametrize(('fields', 'hits'), [
    ({'art': 'https://example.test/cover.jpg'}, 0),
    ({'artist_credits': [{'name': 'Artist'}]}, 0),
    ({'year': '2000'}, 0),
    ({'bpm': 120}, 0),
    ({'danceability': 0}, 0),
    ({'genre': 'Rock', 'bpm': 120}, 1),
    ({'genre': '  '}, 0),
    ({'genre': None, 'artist_credits': [], 'art': '  '}, 0),
    ({}, 0),
])
def test_genre_suggestions_exclude_other_metadata_and_count_one_answer_once(reports, fields, hits):
    reports.repository.provider_outcome_facts.return_value = {
        'runtime': True, 'tracks': {}, 'sources': {},
        'states': [{'provider': 'one', 'provider_id': 5, 'recording_id': 10, 'status': 'found', 'at': 10}]}
    reports.read_document.side_effect = None
    reports.read_document.return_value = {'fields': fields}
    row, = reports.provider_outcomes()['providers']
    assert (row['checked'], row['offered'], row['used']) == (1, hits, 0)
    reports.read_document.assert_called_once_with('alternatives', (10, 5), 10., missing=True)


def test_runtime_provider_rates_use_the_latest_genre_answer(reports):
    reports.repository.provider_outcome_facts.return_value = {
        'runtime': True,
        'tracks': {1: {'id': 1, 'recording_id': 10, 'genre': 'Rock'},
                   2: {'id': 2, 'recording_id': 10, 'genre': 'Rock'}},
        'sources': {(10, None, 'genre'): 'one'},
        'states': [{'provider': 'one', 'provider_id': 5, 'recording_id': 10, 'status': 'found', 'at': 999999.,
                    'file': (7, 'digest', 50)}]}
    reports.read_document.side_effect = None
    reports.read_document.return_value = {'entry_id': 1, 'fields': {'genre': 'Pop'}}
    result, = reports.provider_outcomes()['providers']
    # A new, different suggestion does not erase the saved genre's source.
    assert result['offered'] == 1 and result['used'] == 1
    reports.read_document.assert_called_with('alternatives', (10, 5), 999999., missing=True,
                                             reference=(7, 'digest', 50))
    assert reports.provider_outcomes()['providers'] == [result]
    assert reports.read_document.call_count == 1
    reports.read_document.return_value = {'entry_id': 1, 'fields': {'genre': 'Rock'}}
    reports.repository.provider_outcome_facts.return_value['states'][0]['at'] = 1_000_000.
    assert reports.provider_outcomes()['providers'][0]['used'] == 1


def test_provider_rates_do_not_infer_a_genre_from_an_expired_metadata_match(reports):
    reports.repository.provider_outcome_facts.return_value = {
        'runtime': True, 'tracks': {}, 'sources': {},
        'states': [{'provider': 'one', 'provider_id': 5, 'recording_id': 10, 'status': 'found', 'at': 999999.},
                   {'provider': 'two', 'recording_id': 20, 'status': 'no_match'}]}
    reports.read_document.side_effect = None
    reports.read_document.return_value = None
    assert [(row['provider'], row['checked'], row['offered'], row['offer_pct'])
            for row in reports.provider_outcomes()['providers']] == [('one', 1, 0, 0.), ('two', 1, 0, 0.)]
    saved = reports.repository.save_missing_provider_outcomes.call_args.args[0]
    assert [json.loads(row[0]) for row in saved] == [[[999999., True, None]], [[0, False, None]]]


def test_provider_outcomes_persist_false_defers_writes_and_chunks_backfill(reports):
    reports.repository.provider_outcome_facts.return_value = {
        'runtime': True, 'tracks': {}, 'sources': {},
        'states': [{'provider': 'one', 'provider_id': 5, 'recording_id': i, 'status': 'no_match', 'at': float(i)}
                   for i in range(5)]}
    seen = []
    ledger = reports.provider_outcomes(persist=False, on_missing=seen.extend)
    assert ledger['providers'][0]['checked'] == 5
    reports.repository.save_missing_provider_outcomes.assert_not_called()
    assert len(seen) == 5
    reports.save_missing_provider_outcomes(seen, batch_size=2)
    assert [len(call.args[0]) for call in reports.repository.save_missing_provider_outcomes.call_args_list] == [2, 2, 1]


def test_ledger_keeps_selected_genres_without_retained_provider_answers(reports):
    reports.repository.provider_outcome_facts.return_value = {
        'runtime': False,
        'tracks': {1: {'id': 1, 'recording_id': 10, 'genre': 'Rock'},
                   2: {'id': 2, 'recording_id': 20, 'genre': 'Rock'}},
        'sources': {(10, None, 'genre'): 'one', (20, None, 'genre'): 'legacy_unknown'},
        'states': []}
    ledger = reports.provider_outcomes()
    rows = {row['provider']: row for row in ledger['providers']}
    assert ledger['total'] == 2
    assert rows['one']['used'] == 1
    assert ledger['accounting'] == {'provider': 1, 'manual': 0, 'retained': 1}
    assert rows['one']['offer_pct'] is None
    assert rows['one']['win_pct'] == 100
    assert set(rows) == {'one'}


def test_reset_uses_the_recording_source_instead_of_an_old_video_choice(reports):
    reports.repository.provider_outcome_facts.return_value = {
        'runtime': False,
        'tracks': {1: {'id': 1, 'recording_id': 10, 'genre': 'Rock',
                       'metadata_corrections': '[[1,1,"genre","user","reset",null,null,1]]'}},
        'sources': {(10, None, 'genre'): 'one'},
        'overrides': {(1, 'genre'): 'two'},
        'states': []}
    row, = reports.provider_outcomes()['providers']
    assert row['provider'] == 'one' and row['used'] == 1


def conflict(*, field='genre', current='Jazz', candidates=(), **facts):
    return {'track_id': 1, 'title': 'Song', 'artist': 'Artist', 'video_id': 'v1',
            'mb_recording_id': None, 'field': field, 'evidence': {'candidates': list(candidates)},
            'current': current, 'selected_source': None, 'findings': [], 'overridden': False, **facts}


@pytest.mark.parametrize('field,current,values', [
    ('genre', 'Jazz', [' jazz ', 'JAZZ']),
    ('danceability', 0.5, ['0.500', 0.5]),
    ('genre', None, ['', None]),
])
def test_choices_merge_equivalent_values_and_preserve_all_sources(reports, field, current, values):
    row = conflict(field=field, current=current,
        candidates=[{'provider': 'one', 'value': values[0]}, {'provider': 'two', 'value': values[1]}])
    reports.repository.enrichment_conflict_detail.return_value = row
    result = reports.enrichment_conflict_detail(1, row['field'])
    assert result['can_resolve']
    assert len(result['options']) == 1
    option = result['options'][0]
    assert option['current'] and option['providers'] == ['one', 'two']
    assert option['label'] == ('Not set' if current is None else current)
    assert 'evidence' not in result and 'findings' not in result
    reports.read_document.assert_not_called()


def test_saved_choice_keeps_its_position_and_stable_id_after_resolution(reports):
    candidates = [{'provider': 'one', 'value': 'Jazz'}, {'provider': 'two', 'value': 'Blues'}]
    reports.repository.enrichment_conflict_detail.return_value = conflict(current='Jazz', candidates=candidates)
    before = reports.enrichment_conflict_detail(1, 'genre')['options']
    reports.repository.enrichment_conflict_detail.return_value = conflict(current='Blues', candidates=candidates, overridden=True)
    after = reports.enrichment_conflict_detail(1, 'genre')['options']
    assert [option['id'] for option in before] == [option['id'] for option in after]
    assert [option['value'] for option in after] == ['Jazz', 'Blues']
    assert after[1]['current'] and after[1]['source_note'] == 'Your choice'


def test_current_value_outside_candidates_retains_its_provenance(reports):
    reports.repository.enrichment_conflict_detail.return_value = conflict(current='Fusion',
        candidates=[{'provider': 'one', 'value': 'Jazz'}], selected_source='manual',
        findings=[{'provider': 'old', 'value': 'fusion'}, {'provider': 'ignored', 'value': 'Rock'}])
    options = reports.enrichment_conflict_detail(1, 'genre')['options']
    assert options[0]['value'] == 'Fusion'
    assert options[0]['providers'] == ['manual', 'old']
    assert options[0]['source_note'] == ''


@pytest.mark.parametrize('current,note', [(None, 'No saved value'), ('Mystery', 'Saved locally; original source not recorded')])
def test_unknown_field_and_missing_source_have_clear_labels(reports, current, note):
    reports.repository.enrichment_conflict_detail.return_value = conflict(field='unknown', current=current)
    result = reports.enrichment_conflict_detail(1, 'unknown')
    assert not result['can_resolve']
    assert result['options'][0]['source_note'] == note


def test_runtime_conflicts_keep_old_candidate_evidence(reports):
    reports.repository.unresolved_conflicts_for_playlist.return_value = [
        {'track_id': 1, 'field': 'genre', 'evidence': {'reference': (7, 2), 'updated_at': 1000000}}]
    reports.read_document.side_effect = None
    reports.read_document.return_value = {'candidates': [
        {'provider': 'fresh', 'value': 'Jazz'},
        {'provider': 'expired', 'value': 'Rock', 'at': 1000000 - ALTERNATIVE_SECONDS},
    ]}
    assert reports.unresolved_conflicts_for_playlist(3) == [
        {'track_id': 1, 'field': 'genre', 'candidates': [
            {'provider': 'fresh', 'value': 'Jazz'},
            {'provider': 'expired', 'value': 'Rock', 'at': 1000000 - ALTERNATIVE_SECONDS}]}]
    reports.read_document.assert_called_once_with('conflicts', (7,), 2)


def test_genre_provenance_combines_provider_values_and_unrecorded_conflict_sources(reports):
    reports.repository.genre_provenance_facts.return_value = {
        'track': {'id': 1, 'video_id': 'v1', 'title': 'Song', 'artist': 'Artist', 'genre': 'Jazz'},
        'runtime': False, 'provider_references': [],
        'candidates': [{'provider': 'one', 'value': 'Jazz'}, {'provider': 'two', 'value': 'Jazz'}],
        'conflict': {'candidates': [{'provider': 'one', 'value': 'Jazz'}, {'provider': None, 'value': 'Blues'}]}}
    result = reports.genre_provenance(1)
    assert result['options'] == [{'value': 'Jazz', 'providers': ['one', 'two']},
                                 {'value': 'Blues', 'providers': ['unknown']}]
    assert len(result['candidates']) == 3
    reports.read_document.assert_not_called()


def test_runtime_provenance_keeps_old_and_skips_missing_provider_documents(reports):
    reports.repository.genre_provenance_facts.return_value = {
        'track': {'id': 1, 'video_id': 'v1', 'title': 'Song', 'artist': 'Artist', 'genre': 'Jazz'},
        'runtime': True, 'candidates': [], 'conflict': None,
        'provider_references': [
            {'recording_id': 8, 'provider_id': 1, 'provider': 'expired', 'at': 1000000 - ALTERNATIVE_SECONDS},
            {'recording_id': 8, 'provider_id': 2, 'provider': 'fresh', 'at': 999999},
            {'recording_id': 8, 'provider_id': 3, 'provider': 'missing', 'at': 999998},
        ]}
    reports.read_document.side_effect = [{'fields': {'genre': 'Rock'}}, {'fields': {'genre': 'Jazz'}}, None]
    assert reports.genre_provenance(1)['options'] == [
        {'value': 'Rock', 'providers': ['expired']}, {'value': 'Jazz', 'providers': ['fresh']}]
    assert [call.args for call in reports.read_document.call_args_list] == [
        ('alternatives', (8, 1), float(1000000 - ALTERNATIVE_SECONDS)),
        ('alternatives', (8, 2), 999999.), ('alternatives', (8, 3), 999998.)]


@pytest.mark.parametrize('rows,buckets,expected', [
    ([], 3, []), ([{'first': 10, 'last': 10}], 3, [{'t': 10, 'n': 1, 'refresh': 0}]),
    ([{'first': 10, 'last': 10}, {'first': 20, 'last': 50}], 4,
     [{'t': 10., 'n': 1, 'refresh': 0}, {'t': 20., 'n': 2, 'refresh': 0}, {'t': 30., 'n': 2, 'refresh': 0},
      {'t': 40., 'n': 2, 'refresh': 0}, {'t': 50., 'n': 2, 'refresh': 1}]),
])
def test_timeline_counts_first_passes_once_and_latest_refresh_separately(reports, rows, buckets, expected):
    reports.repository.processed_timestamps.return_value = rows
    assert reports.processed_timeline(buckets) == expected


def test_runs_keep_counts_and_cumulative_completion_times(reports):
    reports.repository.run_histories.return_value = [
        '[["first",10,false],["second",50,true]]',
        '[["first",20,false],["second",40,true]]',
        '[["first",10,false],["second",30,false]]',
    ]
    assert reports.run_timelines() == [
        {'id': 'second', 'started_at': 40, 'finished_at': 50, 'count': 2,
         'points': [{'t': 40, 'n': 1}, {'t': 50, 'n': 2}]},
    ]


def test_retried_recording_counts_once_in_each_run(reports):
    reports.repository.run_histories.return_value = [
        '[["initial",1,0],["repeat",20,1],["repeat",30,1]]',
        '[["initial",2,0],["repeat",25,1]]',
    ]
    assert reports.run_timelines() == [
        {'id': 'repeat', 'started_at': 25, 'finished_at': 30, 'count': 2,
         'points': [{'t': 25, 'n': 1}, {'t': 30, 'n': 2}]}]
