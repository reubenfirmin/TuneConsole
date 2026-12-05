"""Opt-in range and composition checks using real published Library ranks."""
import json
import time
from pathlib import Path
from statistics import mean, median
from threading import RLock
from types import SimpleNamespace

import pytest

from tests.library_image.fixtures import report_file
from tests.schema.actual_library import copy_readonly_library
from yt_playlist.controllers.music_api import MusicAPI
from yt_playlist.core.store import Store
from yt_playlist.rec import musical_character, radio_intensity
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.rec.radio_directions import RadioDirections
from yt_playlist.rec.radio_policy import RadioPolicy
from yt_playlist.repos.music_api import MusicAPIRepo
from yt_playlist.web.radio_listening import RadioListening
from yt_playlist.web.radio_recording_playback import RecordingRadioPlayback
from yt_playlist.web.radio_state import Phase, Session


def selection_evidence(track):
    provenance = musical_character.provenance(track)
    ensemble = provenance['intensity_ensemble'] or {}
    component = ensemble.get('components', {}).get(ensemble.get('selected'), {})
    return {'title': track['title'], 'key': track['key'],
            'intensity': radio_intensity.evidence(track),
            'confidence': musical_character.intensity_confidence(track),
            'source': component.get('source'), 'provenance': provenance}


@pytest.mark.parametrize('app_owned', [False, True], ids=['native', 'recording-playlist'])
def test_intensity_ranges_on_published_library(request, tmp_path, monkeypatch, app_owned):
    source = request.config.getoption('--schema-source-db')
    output = request.config.getoption('--radio-tuning-report')
    if not source or not output:
        pytest.skip('Supply a managed library and --radio-tuning-report')
    output = Path(output)
    output = output.with_name(output.stem + ('-recording' if app_owned else '-native') + output.suffix)
    report = {'cases': [], 'app_owned': app_owned,
              'network': 'unused; no playback or provider requests'}
    database = copy_readonly_library(Path(source).resolve(strict=True), tmp_path / 'ranges.db',
                                    monkeypatch, report)
    store = Store(database)
    candidates = None
    try:
        store.init_schema()
        at = report['managed_library']['created_at']
        candidates = RadioCandidates(store, at)
        candidates.rng.seed(1933)
        group = max(candidates.cluster_members, key=candidates.cluster_members.get)
        seed, queued = candidates._initial_track_group_pool(group)[:2]
        report['recordings'] = store.conn.execute('SELECT count(*) FROM recordings').fetchone()[0]
        report['generation'] = candidates.prepared.generation
        controller = RadioListening(store, None, None, RLock(), lambda: at)
        policy = RadioPolicy(store, lambda: at)
        # The real library can select local recordings. Give the isolated
        # playlist writer their catalog entries; this check measures selection
        # and saved occurrences, not whether the owner's drive is mounted here.
        local_tracks = {
            row['local_id']: {
                'available': True,
                'recordingReference': f"recording:{row['recording_id']}",
                'entry': {'source': 'local', 'localId': row['local_id'],
                          'mediaUrl': f"/local-audio/{row['local_id']}"},
            }
            for row in store.conn.execute('''SELECT local_id, recording_id FROM track_sources
                                             WHERE local_id IS NOT NULL AND available=1''')
        }
        api = MusicAPI(MusicAPIRepo(store), profiles=store.musical_profiles, tracks=store.tracks,
                       playlists=store.playlists.repository,
                       music=SimpleNamespace(catalog={'tracks': local_tracks, 'copies': {}, 'albums': {}}))
        recording = RecordingRadioPlayback(
            store, lambda: api, policy, lambda: at,
            lambda session: policy.update_directions(session.candidate_view(), session.history_view()))
        for share in (.08, .5, .85):
            # Start from a different setting so Apply at Both also exercises
            # the ordinary app-owned change, rather than its unchanged fast path.
            before = candidates.for_tuning({**candidates.tuning, 'energy': .25}) if app_owned else candidates
            tracks = [seed, queued] if app_owned else [seed]
            session = Session(None, before, store.accounts.get_master_account().id, 'Range check',
                              app_owned=app_owned, phase=Phase.PLAYING, tracks=tracks,
                              selected=list(tracks), heard=[seed], position=0, furthest=0,
                              directions=RadioDirections(before, seed))
            if app_owned:
                with store.read_view() as reader:
                    repository = MusicAPIRepo(reader)
                    recordings, _ = repository.recording_references([track['key'] for track in tracks], ())
                    sources = repository.sources_for(recordings.values())
                    entries = [(next(source['id'] for source in sources[recordings[track['key']]]
                                     if source.get('video_id') == track['video_id']),
                                recordings[track['key']], None) for track in tracks]
                session.local_id = store.playlists.create_device_playlist(
                    'Range check', entries, generated=True, now=at)
                occurrence = store.playlists.device_playlist(session.local_id)['entries'][0]['id']
            tuned = candidates.for_tuning({**candidates.tuning, 'energy': share})
            started = time.perf_counter()
            if app_owned:
                recording.music = lambda: pytest.fail('Apply must not dispatch audio or contact a provider')
                recording.tune(session, tuned.tuning)
                saved = store.playlists.device_playlist(session.local_id)
                assert [entry['id'] for entry in saved['entries']] == [occurrence]
            else:
                assert controller.tune(session, tuned)
            apply_seconds = time.perf_counter() - started
            heads = [slot['tracks'][0]['key'] for slot in session.directions.slots]
            started = time.perf_counter()
            controller.fill_tuned_streams(session, cancelled=lambda: False)
            fill_seconds = time.perf_counter() - started
            assert heads == [slot['tracks'][0]['key'] for slot in session.directions.slots]
            previews = [track for slot in session.directions.slots for track in slot['tracks']]
            assert [len(slot['tracks']) for slot in session.directions.slots] == [6] * 4
            assert session.tracks == session.heard == [seed] and session.position == 0
            assert session.directions.energy_start == 1
            started = time.perf_counter()
            if app_owned:
                recording.music = lambda: api
                continuation = []
                for _ in range(20):
                    saved = store.playlists.device_playlist(session.local_id)
                    previous_occurrences = [entry['id'] for entry in saved['entries']]
                    response = recording.advance(session, saved['entries'][-1]['id'])
                    assert len(response) == 1
                    updated = store.playlists.device_playlist(session.local_id)
                    assert [entry['id'] for entry in updated['entries'][:-1]] == previous_occurrences
                    assert len(session.tracks) == len(updated['entries']) == len(previous_occurrences) + 1
                    assert response[0]['occurrenceId'] == updated['entries'][-1]['id']
                    continuation.append(session.tracks[-1])
            else:
                continuation = session.directions.continue_sequence([seed], [], seed, (), depth=20)
            continuation_seconds = time.perf_counter() - started
            assert len(continuation) == 20
            values = [radio_intensity.evidence(track) for track in [*previews, *continuation]]
            known = [value for value in values if value is not None]
            report['cases'].append({
                'share': share, 'apply_seconds': apply_seconds, 'fill_seconds': fill_seconds,
                'continuation_seconds': continuation_seconds,
                'previews': [selection_evidence(track) for track in previews],
                'continuation': [selection_evidence(track) for track in continuation],
                'unknown': len(values) - len(known),
                'minimum': min(known) if known else None, 'maximum': max(known) if known else None,
                'mean': mean(known) if known else None, 'median': median(known) if known else None,
            })
            assert all(radio_intensity.permits(value, share) for value in values)
            assert known
            if share == .08:
                assert None not in values and max(known) < .8047414629754197
            # These fixture checks distinguish the named calm examples around
            # .19-.29 and energetic examples around .72-.80 from the failed
            # all-moderate replay. They do not set production eligibility cuts.
            if share in (.08, .5):
                assert min(known) < .3
            if share in (.5, .85):
                assert max(known) > .72
            if share == .85:
                assert any(value < .6 for value in known)  # Softer variety survives.
                # Predominance means the selected half of the permitted range
                # leans upward; it is not a universal song-score cutoff.
                lower = max(0., share - radio_intensity.NEUTRAL)
                upper = min(1., share + radio_intensity.NEUTRAL)
                middle = (lower + upper) / 2
                for selection in (previews, continuation):
                    measured = [radio_intensity.evidence(track) for track in selection]
                    measured = [value for value in measured if value is not None]
                    assert median(measured) > middle
        calm, both, energetic = report['cases']
        assert calm['mean'] < both['mean'] < energetic['mean']
        assert calm['median'] < both['median'] < energetic['median']
    finally:
        if candidates is not None:
            candidates.close()
        store.conn.close()
        report_file(output).write_text(json.dumps(report, indent=2) + '\n')
