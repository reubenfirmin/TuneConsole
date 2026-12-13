"""Prediction policy and ordered persistence with explicit mocked owners."""
from contextlib import nullcontext
import hashlib
from unittest.mock import Mock, call, create_autospec

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.controllers.genres import Genres
from yt_playlist.controllers.recommendation_refresh import RecommendationRefresh
from yt_playlist.controllers.vibe_predictions import VibePredictions
from yt_playlist.controllers.vibe_models import VibeModels
from yt_playlist.core import vibe_publication
from yt_playlist.repos.audio_metadata_files import AudioMetadataFiles
from yt_playlist.core.audio_vibe_contract import INTENSITY_ENERGIZE
from yt_playlist.core.evidence_ledger import canonical
from yt_playlist.repos.sample_files import SampleFiles
from yt_playlist.composition.vibe_provenance import ProvenanceFiles
from yt_playlist.repos.vibe_predictions import VibePredictionsRepo

pytestmark = pytest.mark.usefixtures('no_database')


@pytest.fixture
def predictions():
    service = VibePredictions(
        create_autospec(VibePredictionsRepo, instance=True, spec_set=True),
        create_autospec(ProvenanceFiles, instance=True, spec_set=True),
        create_autospec(SampleFiles, instance=True, spec_set=True),
        create_autospec(AudioMetadataFiles, instance=True, spec_set=True),
        create_autospec(VibeModels, instance=True, spec_set=True),
        create_autospec(RecommendationRefresh, instance=True, spec_set=True),
        create_autospec(Genres, instance=True, spec_set=True))
    service.metadata.retained.side_effect = nullcontext
    service.samples.retained.side_effect = nullcontext
    service.genres.feature_axes.return_value = {'techno': ('electronic', 'techno')}
    service.provenance.describe.return_value = [], []
    service.provenance.stage_reserved.return_value = [], []
    service.provenance.target_artists.return_value = {9: [4]}
    service.repository.publication_facts.return_value = facts()
    return service


def facts():
    return {'ids': {'song': 3}, 'next_measurement': 7, 'next_prediction': 10,
            'previous': {}, 'measurements': {}, 'originals': {1: ('relax', 1), 2: ('relax', 2)},
            'artists': {4}, 'provenance': {}, 'provenance_files': []}


def track():
    return {'evidence': None, 'artist': [4], 'genre': 'techno'}


def fit(**changes):
    return {'source': 'artist', 'score': .8, 'support': .6, 'inputs': {'one': 1, 'two': 2}, **changes}


def previous(pid=9):
    return dict(recording_id=3, vibe='relax', score=.8, support=.6, source='artist', measurement_id=None,
                prediction_id=pid, subgenre_key='techno',
                recordings=None, variance=None)


def test_prediction_admission_and_file_preparation_use_detached_sql_facts(predictions):
    plan = predictions.prepare_publication({'song': track()}, {'song': {'relax': fit()}}, {'cohort'}, 20)
    assert plan.predictions == [(10, 3, 'relax', .8, .6, None, 'artist', 20)]
    assert plan.provenance == [(10, {1, 2}, [4])]
    predictions.repository.publication_facts.assert_called_once_with(['song'], [], {1, 2}, {4})
    predictions.provenance.describe.assert_called_once_with(plan.provenance)


def test_snapshot_preparation_commits_reservation_on_original_writer_before_file_io(predictions):
    events, record = [], {'raw': b'pack', 'digest': b'x' * 32, 'size': 4, 'markers': [(10, b'y' * 32, 2)]}
    writer = create_autospec(VibePredictionsRepo, instance=True, spec_set=True)
    predictions.file_repository = writer
    predictions.provenance.describe.return_value = [record], [1, 2]
    writer.reserve_provenance.side_effect = lambda records: events.append('reserve') or [41]
    predictions.provenance.stage_reserved.side_effect = lambda records: events.append('file') or (['staged'], ['marker'])
    plan = predictions.prepare_publication({'song': track()}, {'song': {'relax': fit()}}, [], 20)
    assert events == ['reserve', 'file']
    assert plan.file_records == [{**record, 'file_id': 41}]
    assert (plan.staged, plan.markers, plan.roots) == (['staged'], ['marker'], [1, 2])
    predictions.repository.reserve_provenance.assert_not_called()


def test_incomplete_reservation_does_not_touch_files(predictions):
    predictions.provenance.describe.return_value = [{'raw': b'pack'}], []
    predictions.repository.reserve_provenance.return_value = []
    with pytest.raises(ValueError, match='Incomplete'):
        predictions.prepare_publication({'song': track()}, {'song': {'relax': fit()}}, [], 20)
    predictions.provenance.stage_reserved.assert_not_called()


def test_expiry_and_history_commit_before_provenance_and_model_collection(predictions):
    events = []
    predictions.repository.expire_provenance.side_effect = lambda now: events.append('expiry committed') or 2
    predictions.provenance.history.side_effect = lambda: nullcontext(5)
    predictions.repository.retire_history.side_effect = lambda *args: events.append('history committed') or (3, 9)
    predictions.provenance.save_history.side_effect = lambda after: events.append('cursor saved')
    predictions.provenance.garbage.side_effect = lambda **kw: events.append('files') or nullcontext(iter(()))
    predictions.models.collect.side_effect = lambda now: events.append('models')
    assert predictions.maintain(20) == 5
    assert events == ['expiry committed', 'history committed', 'cursor saved', 'files', 'models']


def test_failed_history_commit_preserves_cursor_and_skips_file_collection(predictions):
    predictions.provenance.history.side_effect = lambda: nullcontext(7)
    predictions.repository.retire_history.side_effect = OSError('interrupted')
    with pytest.raises(OSError, match='interrupted'):
        predictions.maintain(20)
    predictions.provenance.save_history.assert_not_called()
    predictions.provenance.garbage.assert_not_called()
    predictions.models.collect.assert_not_called()


def test_file_collection_checks_detached_sql_owners_before_pruning(predictions):
    from yt_playlist.core.file_collection import ORPHAN_GRACE_SECONDS

    predictions.provenance.garbage.side_effect = lambda **kw: nullcontext(iter([('path', 'content', 41)]))
    predictions.repository.provenance_referenced.return_value = True
    assert predictions.collect_provenance(50, 2) == 1
    predictions.repository.provenance_referenced.assert_called_once_with(41)
    predictions.provenance.prune.assert_called_once_with('path', 'content', ready=True,
                                                        before=50 - ORPHAN_GRACE_SECONDS)


@pytest.mark.parametrize('originals', [{1: ('relax', 3), 2: ('relax', 2)},
    {1: ('relax', 1), 2: ('relax', 1)}, {1: ('energize', 1), 2: ('relax', 2)}, {1: ('relax', 1)}])
def test_self_repeated_wrong_vibe_and_missing_contributors_fail_before_files(predictions, originals):
    predictions.repository.publication_facts.return_value['originals'] = originals
    with pytest.raises(ValueError, match='distinct original'):
        predictions.prepare_publication({'song': track()}, {'song': {'relax': fit()}}, [], 20)
    predictions.provenance.describe.assert_not_called()


@pytest.mark.parametrize('change', ['artist', 'genre'])
def test_unknown_conditioning_fails_before_file_preparation(predictions, change):
    if change == 'artist':
        predictions.repository.publication_facts.return_value['artists'] = set()
    else:
        predictions.genres.feature_axes.return_value = {'techno': ('electronic', None)}
    with pytest.raises(ValueError, match='conditioning|canonical'):
        predictions.prepare_publication({'song': track()}, {'song': {'relax': fit()}}, [], 20)
    predictions.provenance.describe.assert_not_called()


def test_identical_prediction_reuses_calculation_with_saved_target_credits(predictions):
    saved = predictions.repository.publication_facts.return_value
    saved['previous'] = {3: {'relax': previous()}}
    saved['provenance'] = {9: (hashlib.sha256(canonical([1, 2])).digest(), 'ready', None)}
    plan = predictions.prepare_publication({'song': track()}, {'song': {'relax': fit()}}, [], 20)
    assert not plan.predictions and not plan.publications and not plan.provenance
    predictions.provenance.describe.assert_called_once_with([])
    predictions.repository.reserve_provenance.assert_not_called()
    predictions.provenance.stage_reserved.assert_not_called()


@pytest.mark.parametrize('stored', [(.1, .6, 'provider_measurement'),
    (.8000000000000002, .6, 'provider_measurement'), (.8, .6000000000000001, 'provider_measurement'),
    (.8, .6, 'audio_measurement')])
def test_changed_measurement_gets_a_new_calculation(predictions, stored):
    saved = predictions.repository.publication_facts.return_value
    saved['measurements'] = {(3, 'relax', *stored): (7, *stored)}
    saved['next_measurement'] = 8
    value = {**track(), 'evidence': {'source': 'provider_measurement', 'input_digest': 'digest',
                                    'fits': {'relax': {'score': .8, 'support': .6}}}}
    plan = predictions.prepare_publication({'song': value}, {'song': {}}, [], 20)
    assert len(plan.measurements) == 1
    assert plan.measurements[0][0] != 7
    assert plan.measurements[0][3:6] == (.8, .6, 'provider_measurement')


def test_file_publication_precedes_sql_and_notification(predictions):
    events = []
    file = Mock()
    file.publish.side_effect = lambda: events.append('file')
    plan = vibe_publication.PreparedVibes([], [], [], [('score',)], [], {'@joint-artist:relax:4'}, staged=[file])
    predictions.repository.publish_prepared.side_effect = lambda *args, **kwargs: events.append('sql')
    predictions.refresh.publish_notification.side_effect = lambda: events.append('notify')
    predictions.publish_prepared(plan)
    assert events == ['file', 'sql', 'notify']
    predictions.repository.publish_prepared.assert_called_once_with(plan, cohorts=['@joint-artist:relax:4'])


def test_failed_file_does_not_write_sql_or_acknowledge_predictions(predictions):
    file = Mock()
    file.publish.side_effect = OSError('full')
    plan = vibe_publication.PreparedVibes([], [], [], [], [], set(), staged=[file])
    with pytest.raises(OSError, match='full'):
        predictions.publish_prepared(plan)
    predictions.repository.publish_prepared.assert_not_called()
    predictions.refresh.publish_notification.assert_not_called()


def test_broken_sample_run_falls_back_to_the_next_complete_playback(predictions):
    source = {'metadata': {'genre': 'Techno'}, 'choices': {}, 'sources': []}
    predictions.repository.input_facts.return_value = {'song': {
        'artists': [4], 'recording': 3, 'sources': {'video': source}, 'next_run_offset': None,
        'runs': {(2, 'video', 'broken'): [{'id': f'broken-{i}'} for i in range(3)],
                 (1, 'video', 'complete'): [{'id': str(i)} for i in range(3)]}}}
    predictions.samples.read.side_effect = [OSError('missing'), {'id': 'broken-1'}, {'id': 'broken-2'},
                                           {'id': '0'}, {'id': '1'}, {'id': '2'}]
    value = predictions.inputs(['song'], usable_samples=lambda rows: rows)['song']
    assert value['samples'] == [{'id': '0'}, {'id': '1'}, {'id': '2'}]
    assert value['metadata']['genre'] == 'Techno'
    assert value['artist'] == [4]
    assert not value['needs_fresh_audio']


def test_changed_target_credits_create_history_even_with_identical_score_and_inputs(predictions):
    saved = predictions.repository.publication_facts.return_value
    saved['previous'] = {3: {'relax': previous()}}
    saved['provenance'] = {9: (hashlib.sha256(canonical([1, 2])).digest(), 'ready', None)}
    predictions.provenance.target_artists.return_value = {9: [5]}
    plan = predictions.prepare_publication({'song': track()}, {'song': {'relax': fit()}}, [], 20)
    assert plan.predictions == [(10, 3, 'relax', .8, .6, None, 'artist', 20)]
    assert plan.provenance == [(10, {1, 2}, [4])]


@pytest.mark.parametrize('channel', [None, 'relax', INTENSITY_ENERGIZE])
def test_retained_profile_scores_are_replaced_or_removed_from_sql_rows(predictions, channel):
    dimensions = {'relaxed': {'value': .3, 'support': 1}}
    profiles = {'song': {'version': 'older-profile', 'dimensions': dimensions,
        'vibes': {'fits': {'relax': {'score': .99}},
                  'intensity_fits': {'energize': {'score': .99}}}}}
    predictions.repository.overlay_rows.return_value = [] if channel is None else [('song', {
        'vibe': channel, 'score': 0., 'support': .7, 'source': 'artist',
        'recordings': 3,
        'variance': .01, 'prediction_id': 42})]

    result = predictions.overlay(profiles)['song']

    assert result['version'] == 'older-profile'
    assert result['dimensions'] is dimensions
    if channel is None:
        assert 'vibes' not in result
    else:
        section, key = ('intensity_fits', 'energize') if channel == INTENSITY_ENERGIZE else ('fits', channel)
        assert result['vibes'][section][key]['score'] == 0.
        assert 'inputs_version' not in result['vibes'][section][key]
        assert all(fit['score'] != .99 for section in ('fits', 'intensity_fits')
                   for fit in result['vibes'].get(section, {}).values())
