"""Replay independent ordinary On Air work on the managed private library."""
from contextlib import closing
from copy import deepcopy
import json
from threading import Event
import time

import pytest
from fastapi.testclient import TestClient

from tests.library_image.fixtures import managed_database, report_file
from tests.test_playlist_mirroring import MirrorClient
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.rec import radio_intensity
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.rec.radio_restored import RestoredCandidates
from yt_playlist.web.radio_persistence import restore
from yt_playlist.web.radio_state import Phase


def test_captured_session_refills_independently_through_ordinary_queue_events(monkeypatch):
    evidence = {'provider': 'controlled MirrorClient; no live app or audible playback'}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a managed private library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.24.dev0')
    from yt_playlist.web.app import create_app

    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        state, _ = store.radio_checkpoints.load()
        assert state and state.get('app_owned'), 'Capture needs a recording-based On Air session'
        clients = {account.id: MirrorClient() for account in store.accounts.get_accounts()}
        app = create_app(store, lambda: clients, background_work=False)
        with TestClient(app, base_url='http://localhost'):
            radio = app.state.ctx.radio
            candidates = RestoredCandidates(store, app.state.ctx.now_fn, state, RadioCandidates)
            s = restore(state, None, None, candidates)
            s.phase = Phase.PLAYING
            radio.session = s
            radio.recordings.reconcile(s)
            before = radio.status()
            evidence.update(episode=s.episode_id, original_position=s.position,
                original_transition=s.transition, tuning=s.candidates.tuning,
                before=[len(branch['tracks']) for branch in before['directions']])
            held, release = Event(), Event()
            active_ready, all_ready, grown = Event(), Event(), Event()
            original = radio.listening.prepare_direction
            publish = radio.direction_jobs.published
            dispatch = radio.recordings.dispatch_update
            held_once = False
            publications = []

            def prepare(session, slot, **kwargs):
                nonlocal held_once
                result = original(session, slot, **kwargs)
                if slot != session.directions.active and not held_once:
                    held_once = True
                    held.set()
                    assert release.wait(90), 'Replay must release the held alternative'
                return result

            def published(session, slot):
                publish(session, slot)
                branch = session.directions.slots[slot]
                publications.append({'slot': slot, 'transition': session.transition,
                    'tracks': [dict(key=track['key'], title=track.get('title'),
                        artist=track.get('artist'), genre=track.get('genre'),
                        intensity=radio_intensity.evidence(track)) for track in branch['tracks']]})
                if slot == session.directions.active and len(branch['tracks']) == 6:
                    active_ready.set()
                if not session.directions.pending and all(
                        branch and len(branch['tracks']) == 6 for branch in session.directions.slots):
                    all_ready.set()

            def queue_grew(session):
                dispatch(session)  # Keep the real queue-growth preparation hook.
                if len(session.tracks) >= session.position + 3:
                    grown.set()

            monkeypatch.setattr(radio.listening, 'prepare_direction', prepare)
            monkeypatch.setattr(radio.direction_jobs, 'published', published)
            monkeypatch.setattr(radio.recordings, 'dispatch_update', queue_grew)
            began = time.monotonic()
            try:
                radio.work.command(lambda: radio.direction_jobs.request(s, force=True))
                assert held.wait(60)
                assert active_ready.wait(60), 'Active preview cannot wait for the held alternative'
                evidence['active_ready_s'] = time.monotonic() - began
                assert not release.is_set()
                assert len(s.directions.slots[s.directions.active]['tracks']) == 6
                if len(s.tracks) < s.position + 3:
                    assert grown.wait(30)
                saved = store.playlists.device_playlist(s.local_id)
                next_row = saved['entries'][s.position + 1]
                previous_transition = s.transition
                grown.clear()
                acknowledged = radio.recording_transition(s.episode_id, next_row['id'])
                assert acknowledged['ok']
                assert s.transition == previous_transition + 1
                assert radio.recording_transition(s.episode_id, next_row['id'])['ok']
                assert s.transition == previous_transition + 1
                # This append's real callback requests ordinary continuation;
                # there is no second explicit jobs.request or short-row probe.
                assert grown.wait(60)
                release.set()
                assert all_ready.wait(90)
                after = radio.status()
                assert [len(branch['tracks']) for branch in after['directions']] == [6, 6, 6, 6]
                heard = {track['key'] for track in s.heard}
                assert all(not heard.intersection(track['key'] for track in branch['tracks'])
                           for branch in after['directions'])
                assert all(len({track['key'] for track in branch['tracks']}) == 6
                           for branch in after['directions'])
                active = s.directions.slots[s.directions.active]
                assert active['tracks'][:2] == s.tracks[s.position + 1:s.position + 3]
                checkpoint, _ = store.radio_checkpoints.load()
                assert checkpoint['transition'] == s.transition
                evidence.update(after=[len(branch['tracks']) for branch in after['directions']],
                    transition=s.transition, heard=[dict(key=track['key'], title=track.get('title'),
                        artist=track.get('artist')) for track in s.heard],
                    queue=[dict(key=track['key'], title=track.get('title'), artist=track.get('artist'))
                           for track in s.tracks], publications=deepcopy(publications),
                    runs=[run for run in radio.work.executions.records()
                          if run['job'] in {'radio_preview_refill', 'radio_stream_replacement'}])
            finally:
                release.set()
                radio.direction_jobs.cancel(s)
                s.stop.set()
                radio.stop_workers()
                assert radio.work.wait(30)
                report_file('radio-independent-previews.json').write_text(json.dumps(evidence, indent=2))
