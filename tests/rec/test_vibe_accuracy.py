"""The accuracy check follows each song's own forecast history."""
import sqlite3

import pytest

from tests.store_fixture_support import file_consumer_store
from yt_playlist.core.vibe_accuracy_files import VibeAccuracyFiles
from yt_playlist.repos import vibe_versions
from yt_playlist.rec import vibe_accuracy


@pytest.mark.parametrize('shared_generation', [None, 1])
def test_checks_last_two_pre_audio_predictions_against_same_first_sample_and_retains_them(file_consumer_store, shared_generation):
    store = file_consumer_store
    titles = ('paired', 'sampled first', 'one generation', 'single forecast',
              'undated audio', 'unsupported audio')
    for title in titles:
        store.tracks.upsert_track(title, title, 'Artist', None, 60)
    songs = dict(store.conn.execute('SELECT title,id FROM recordings'))
    with store.conn:
        songs['outside'] = store.conn.execute(
            "INSERT INTO recordings (identity_key,title,artist) VALUES ('outside','Outside','Artist')"
        ).lastrowid
        audio = vibe_versions.intern(store.conn, 'audio-v1')
        audio_new = vibe_versions.intern(store.conn, 'audio-v2')
        forecast = vibe_versions.intern(store.conn, 'forecast')

        def predict(song, generation, score, at, support=1):
            store.conn.execute(
                'INSERT INTO predictions (recording_id,vibe,score,support,kind,policy_version_id,predicted_at,model_generation) '
                "VALUES (?,'relax',?,?,'artist',?,?,?)",
                (songs[song], score, support, forecast, at,
                 bytes([generation]) * 32 if generation is not None else None))

        def measure(song, score, at, version=audio, support=1):
            store.conn.execute(
                'INSERT INTO measurements (recording_id,vibe,score,support,source,model_version_id,input_digest,measured_at) '
                "VALUES (?,'relax',?,?,'audio_measurement',?,?,?)",
                (songs[song], score, support, version, f'{song}-{version}-{at}', at))

        predict('paired', 1, .2, 10)
        predict('paired', 2, .4, 20)
        predict('paired', 2, .5, 21)
        predict('paired', 3, .7, 30)
        measure('paired', .8, 40)
        measure('paired', .1, 50, audio_new)  # Later direct-score version does not replace the first.
        predict('paired', 4, .8, 60)  # A forecast after audio cannot enter the holdout.

        measure('sampled first', .2, 5)
        predict('sampled first', 1, .3, 10)
        predict('sampled first', 2, .4, 20)
        predict('one generation', shared_generation, .3, 10)
        predict('one generation', shared_generation, .4, 20)
        measure('one generation', .5, 30)
        predict('single forecast', None, .25, 10)
        predict('single forecast', None, .4, None)  # Undated predictions cannot prove they preceded audio.
        predict('single forecast', None, .5, 29, support=0)
        predict('single forecast', None, .8, 30)  # At the audio timestamp is not before it.
        measure('single forecast', .75, 30)
        measure('undated audio', .5, None)
        predict('undated audio', 1, .3, 10)
        predict('undated audio', 2, .4, 20)
        measure('undated audio', .5, 30, audio_new)
        predict('unsupported audio', 1, .3, 10)
        predict('unsupported audio', 2, .4, 20)
        measure('unsupported audio', .5, 30, support=0)
        predict('outside', 1, .3, 10)
        predict('outside', 2, .4, 20)
        measure('outside', .5, 30)

    rows = store.vibe_predictions.repository.accuracy_observations('relax')
    assert {row[0]: row[3:] for row in rows} == {
        songs['paired']: (.5, .7, 2),
        songs['sampled first']: (None, None, 0),
        songs['one generation']: (.3, .4, 2),
        songs['single forecast']: (None, .25, 1),
    }
    state = vibe_accuracy.prepare(store)
    report = store.vibe_models.accuracy.read('relax')
    assert report['prediction_checks'] == {
        str(songs['paired']): {'at': 40, 'prediction': .7, 'measured': .8,
                               'error': pytest.approx(10), 'earlier': .5, 'earlier_error': pytest.approx(30)},
        str(songs['one generation']): {'at': 30, 'prediction': .4, 'measured': .5,
                                      'error': pytest.approx(10), 'earlier': .3, 'earlier_error': pytest.approx(20)},
        str(songs['single forecast']): {'at': 30, 'prediction': .25, 'measured': .75,
                                       'error': pytest.approx(50)},
    }
    assert report['prediction_eligible'] == {
        str(songs['paired']): {'at': 40}, str(songs['sampled first']): {'at': 5},
        str(songs['one generation']): {'at': 30}, str(songs['single forecast']): {'at': 30}}
    view = vibe_accuracy.history(store.vibe_models.accuracy, 'relax')
    assert view['total'] == 2 and view['eligible_total'] == 4
    assert view['unit'] == 'week'
    assert (view['periods'][0]['count'], view['periods'][0]['eligible'],
            view['periods'][0]['single'], view['periods'][0]['missing']) == (2, 4, 1, 1)
    assert view['periods'][0]['errors'] == [[0, 0, 0, 1, 1, 0], [0, 0, 2, 0, 0, 0]]
    assert view['periods'][0]['mean_errors'] == [25., 10.]

    # Partial retention must not degrade a completed pair to one prediction.
    with store.conn:
        store.conn.execute('DELETE FROM predictions WHERE recording_id=? AND predicted_at<30', (songs['paired'],))
    vibe_accuracy.prepare(store, state)
    assert store.vibe_models.accuracy.read('relax') == report

    with store.conn:
        store.conn.execute('DELETE FROM predictions WHERE recording_id=?', (songs['paired'],))
    vibe_accuracy.prepare(store, state)
    assert store.vibe_models.accuracy.read('relax')['prediction_checks'] == report['prediction_checks']
    assert store.vibe_models.accuracy.read('relax')['prediction_eligible'] == report['prediction_eligible']


def test_audio_scores_without_earlier_forecasts_still_make_a_coverage_day(file_consumer_store):
    store = file_consumer_store
    store.tracks.upsert_track('unpredicted', 'Unpredicted', 'Artist', None, 60)
    recording = store.conn.execute("SELECT id FROM recordings WHERE identity_key='unpredicted|artist'").fetchone()[0]
    with store.conn:
        audio = vibe_versions.intern(store.conn, 'audio-v1')
        store.conn.execute(
            "INSERT INTO measurements(recording_id,vibe,score,support,source,model_version_id,input_digest,measured_at) "
            "VALUES (?,'concentrate',.6,1,'audio_measurement',?,'direct-score',86400)",
            (recording, audio))
    vibe_accuracy.prepare(store)
    view = vibe_accuracy.history(store.vibe_models.accuracy, 'concentrate')
    assert view['total'] == 0 and view['eligible_total'] == 1
    assert (view['periods'][0]['count'], view['periods'][0]['eligible'], view['periods'][0]['missing']) == (0, 1, 1)


def test_saved_single_check_remains_coverage_without_fabricating_a_second_prediction(tmp_path):
    files = VibeAccuracyFiles(tmp_path)
    report = {'prediction_checks': {'5': {'at': 1700172800, 'prediction': .3,
                                         'measured': .5, 'error': 20}}}
    files.write('relax', report)
    view = vibe_accuracy.history(files, 'relax')
    assert view['total'] == 0 and view['eligible_total'] == 1
    assert view['periods'][0]['single'] == 1 and view['periods'][0]['missing'] == 0
    assert view['periods'][0]['errors'] == [[0] * 6, [0] * 6]
    assert files.read('relax') == report


def test_prepare_removes_retired_generation_report_without_new_scores(file_consumer_store):
    files = file_consumer_store.vibe_models.accuracy
    old = {'generations': {'first': {'at': 1700000000, 'published': True}}, 'comparisons': {}}
    files.write('relax', old)
    vibe_accuracy.prepare(file_consumer_store)
    assert files.read('relax') == {'prediction_checks': {}, 'prediction_eligible': {}}


def test_unchanged_accuracy_revision_skips_repeat_read(file_consumer_store, monkeypatch):
    store = file_consumer_store
    state = vibe_accuracy.prepare(store)
    if state.revision is None:
        pytest.skip('Store has no durable accuracy revision in this fixture')
    monkeypatch.setattr(store, 'read_view', lambda **_: pytest.fail('unchanged inputs must not rescan'))
    assert vibe_accuracy.prepare(store, state) is state
    with sqlite3.connect(store._db_path) as other:
        other.execute("INSERT INTO settings(key,value) VALUES ('unrelated-accuracy-write','1')")
    assert vibe_accuracy.prepare(store, state) is state
