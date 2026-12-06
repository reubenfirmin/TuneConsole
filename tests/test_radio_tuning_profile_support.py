"""Exercise the opt-in profiler's app harness without an actual-library run."""
import json

import pytest

from tests.schema.check_radio_tuning_actual import (
    _actual_controller, _measure, _prepared, _retained_state,
)
from tests.test_radio_tuning import prepared, radio_tuning_template, store  # noqa: F401
from yt_playlist.rec.radio_candidates import RadioCandidates


@pytest.mark.parametrize('profiled,warm', [(False, True), (True, False)], ids=['warm', 'profile-restored'])
def test_tuning_profile_uses_saved_occurrences_and_independent_stream_workers(
        store, prepared, monkeypatch, tmp_path, profiled, warm):
    at = 1_000_000.
    with _actual_controller(monkeypatch, store, at) as controller:
        started = controller.start(recording_key=prepared[0]['key'])
        assert started['ok'] and started['app_owned'], started
        _prepared(controller)
        first, = started['entries']
        assert controller.rotate_recording(started['episode_id'], first['occurrenceId'])['ok']
        _prepared(controller)
        assert isinstance(controller.session.candidates.planning_model(), RadioCandidates)
        before = _retained_state(controller)
        assert controller.ctx.bridge.now_playing is None

    report = {'timings': {}, 'profiled': profiled}
    path = tmp_path / 'profile.json'
    # This small catalog has no unlocked Vibes surface. Keep the neutral
    # energy control while exercising the real HTTP admission and tuning work.
    values = {'comfort': .17, 'theme': .5, 'energy': .5}
    _measure(store, report, monkeypatch, path, at, values, profiled=profiled, warm=warm)
    saved = json.loads(path.read_text())
    assert saved['http_status'] == 200
    assert saved['saved_tuning'] == values
    assert saved['history_unchanged'] and saved['retained_queue_unchanged']
    assert [len(branch) for branch in saved['directions']] == [6] * 4
    assert saved['final_result']['position'] == before['position'] == 0
    assert saved['timings']['RadioCandidates._score']['calls'] > 0
    if profiled:
        assert path.with_suffix('.pstats').is_file()
        assert saved['profile_top']
