"""Opt-in Chill rotation through Apply, four previews and sustained continuation."""
from collections import Counter
import json
from pathlib import Path
from threading import RLock
import time

import pytest

from tests.library_image.fixtures import report_file
from tests.schema.actual_library import copy_readonly_library
from yt_playlist.core.store import Store
from yt_playlist.rec import radio_intensity, radio_rotation
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.rec.radio_directions import RadioDirections
from yt_playlist.web.radio_listening import RadioListening
from yt_playlist.web.radio_state import Phase, Session


def evidence(track):
    return {**{key: track.get(key) for key in ('key', 'title', 'artist', '_radio_rotation_slot',
                '_radio_last_started', '_radio_last_offered')}, 'intensity': radio_intensity.evidence(track)}


def test_chill_rotation_through_apply_and_all_four_streams(request, tmp_path, monkeypatch):
    source = request.config.getoption('--schema-source-db')
    output = request.config.getoption('--radio-tuning-report')
    if not source or not output:
        pytest.skip('Supply a managed library and --radio-tuning-report')
    report = {'network': 'unused; no playback or provider requests', 'streams': []}
    database = copy_readonly_library(Path(source).resolve(strict=True), tmp_path / 'chill.db', monkeypatch, report)
    store = Store(database)
    candidates = None
    try:
        store.init_schema()
        at = report['managed_library']['created_at']
        candidates = RadioCandidates(store, at)
        candidates.rng.seed(1944)
        group = max(candidates.cluster_members, key=candidates.cluster_members.get)
        seed = candidates._initial_track_group_pool(group)[0]
        session = Session(None, candidates, store.accounts.get_master_account().id, 'Chill rotation',
                          phase=Phase.PLAYING, tracks=[seed], selected=[seed], heard=[seed],
                          position=0, furthest=0, directions=RadioDirections(candidates, seed))
        controller = RadioListening(store, None, None, RLock(), lambda: at)
        tuned = candidates.for_tuning({'comfort': .5, 'energy': .1, 'theme': .5})
        started = time.perf_counter()
        assert controller.tune(session, tuned)
        heads = [slot['tracks'][0]['key'] for slot in session.directions.slots]
        controller.fill_tuned_streams(session, cancelled=lambda: False)
        assert heads == [slot['tracks'][0]['key'] for slot in session.directions.slots]
        report.update(generation=tuned.prepared.generation, apply_and_fill_seconds=time.perf_counter()-started)
        for slot in session.directions.slots:
            preview = slot['tracks']
            started = time.perf_counter()
            continued = session.directions.continue_sequence([seed], preview, slot['anchor'], (), depth=24)
            counts = Counter(track['_radio_rotation_slot'] for track in continued)
            report['streams'].append(dict(preview=[evidence(track) for track in preview],
                continuation=[evidence(track) for track in continued], counts=dict(counts),
                continuation_seconds=time.perf_counter()-started))
            assert len(preview) == 6 and len(continued) == 24
            assert set(track['_radio_rotation_slot'] for track in preview) == set(radio_rotation.KINDS)
            assert min(counts[kind] for kind in radio_rotation.KINDS) >= 7
            assert all(radio_intensity.permits(radio_intensity.evidence(track), .1) for track in continued)
            assert len({track['key'] for track in continued}) == len(continued)
            for index, track in enumerate(continued):
                assert radio_rotation.artist_gap(track, [seed, *continued[:index]]) > radio_rotation.ARTIST_GAP
        assert session.tracks == session.heard == [seed] and session.position == 0
    finally:
        if candidates is not None:
            candidates.close()
        store.conn.close()
        report_file(output).write_text(json.dumps(report, indent=2)+'\n')
