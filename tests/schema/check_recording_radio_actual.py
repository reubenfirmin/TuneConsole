"""Exercise recording-based Radio against a private actual-library snapshot."""
from contextlib import closing
import json
from time import perf_counter, sleep, time

from fastapi.testclient import TestClient
import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.web.app import create_app
from yt_playlist.web.radio_session import PlaylistRadio
from yt_playlist.web.radio_projection import saved_view


def test_seed_defers_streams_until_playback_actual_library(monkeypatch):
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        # This private snapshot preserves the owner's old Radio checkpoint,
        # whose app playlist has since been removed. Exercise a fresh launch
        # against the real catalog without depending on that stale session.
        with store.conn.atomic():
            store.conn.execute('UPDATE radio_sessions SET selected=0 WHERE selected=1')
        app = create_app(store, dict, background_work=False)
        with TestClient(app, base_url='http://localhost'):
            radio = app.state.ctx.radio
            offer = radio.seeds()
            seed = offer['tracks'][0]
            started = radio.start(recording_key=seed['key'], menu_id=offer['menu_id'])
            assert started['ok'] and started['position'] == -1
            assert radio.work.wait(10)
            assert not radio.session.candidates.model_ready
            assert not any(branch['tracks'] for branch in radio.status()['directions'])
            assert radio.session.position == -1 and radio.session.heard == []
            assert len(store.playlists.device_playlist(started['local_id'])['entries']) == 1
            begun = perf_counter()
            assert radio.recording_transition(started['episode_id'], started['entries'][0]['occurrenceId'])['ok']
            deadline = begun + 15
            while perf_counter() < deadline:
                state = radio.status()
                if len([branch for branch in state['directions'] if branch['tracks']]) == 4:
                    break
                sleep(.05)
            else:
                pytest.fail(f"The saved seed never acquired four streams: {radio.status()['directions']}")
            assert radio.session.position == 0 and len(radio.session.heard) == 1
            print(json.dumps({'seed_recording': seed['recording_id'],
                              'streams_after_ack_ms': round((perf_counter() - begun) * 1000, 2),
                              'branch_sizes': [len(branch['tracks']) for branch in state['directions']]}))


def test_acknowledged_radio_preview_actual_library(monkeypatch):
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, dict, background_work=False)
        with TestClient(app, base_url='http://localhost'):
            radio = app.state.ctx.radio
            radio.stop()
            plans = []
            update = radio.policy.update_directions

            def observe_plan(view, history, **kwargs):
                plans.append(history.transition)
                return update(view, history, **kwargs)

            monkeypatch.setattr(radio.policy, 'update_directions', observe_plan)
            offer = radio.seeds()
            seed = offer['tracks'][0]
            started = radio.start(recording_key=seed['key'], menu_id=offer['menu_id'])
            assert started['ok']
            episode = started['episode_id']
            first, = started['entries']
            assert radio.recording_transition(episode, first['occurrenceId'])['ok']
            assert radio.work.wait(30)
            # A report arriving during the unpublished initial plan can cause
            # a retry. Both attempts still use the seed's song-change count.
            assert plans and set(plans) == {0}, plans
            next_entry, = radio.recording_transition(episode, first['occurrenceId'], advance=True)['entries']
            current = next_entry['recordingKey']
            before = radio.status()
            assert current in [track['key'] for branch in before['directions'] for track in branch['tracks']]
            monkeypatch.setattr(radio, '_schedule_recording_directions', lambda _: None)
            acknowledged = radio.recording_transition(episode, next_entry['occurrenceId'])
            assert acknowledged['ok']
            views = (acknowledged, radio.status(), saved_view(radio.persistence.load(), active=True))
            for state in views:
                assert state['tracks'][state['position']]['key'] == current
                assert all(track['key'] != current for branch in state['directions'] for track in branch['tracks'])
            branch = next(branch for branch in before['directions'] if any(
                track['key'] == current for track in branch['tracks']))
            playlist = store.playlists.device_playlist(started['local_id'])
            rejected = radio.select(branch['id'], before['menu_id'], recording_key=current)
            assert not rejected['ok'] and rejected['stale']
            assert store.playlists.device_playlist(started['local_id']) == playlist
            assert radio.recording_transition(episode, first['occurrenceId'])['ok']
            repeated = radio.recording_transition(episode, next_entry['occurrenceId'])
            assert [track['radio_position'] for track in repeated['history']] == [0, 1, 0, 1]
            assert radio.recording_resume(started['local_id'], episode, 1)['entries'] == [next_entry]
            report_file('radio-acknowledgement.json').write_text(json.dumps({
                'seed': seed, 'current': next_entry, 'position': acknowledged['position'], 'planned_transitions': plans,
                'history_positions': [track['radio_position'] for track in repeated['history']],
                'before': before['directions'], 'after': acknowledged['directions']}, indent=2) + '\n')


def test_radio_decay_uses_playback_during_deferred_planning_actual_library(monkeypatch):
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        with store.conn.atomic():
            store.conn.execute('UPDATE radio_sessions SET selected=0 WHERE selected=1')
        app = create_app(store, dict, background_work=False)
        with TestClient(app, base_url='http://localhost'):
            radio = app.state.ctx.radio
            offer = radio.seeds()
            started = radio.start(recording_key=offer['tracks'][0]['key'], menu_id=offer['menu_id'])
            assert started['ok'] and radio.work.wait(30)
            assert radio.status()['directions'] == []
            episode = started['episode_id']
            current = started['entries'][0]['occurrenceId']
            assert radio.recording_transition(episode, current)['ok']
            assert radio.work.wait(30)
            assert len(radio.status()['directions']) == 4
            assert radio.session.transition == 0
            initial = radio.status()
            # Hold background planning to establish that an actual playback
            # acknowledgement updates bars without waiting for a new menu.
            monkeypatch.setattr(radio.recordings, 'schedule_directions', lambda _: None)
            observations = []
            for changes in (1, 2, 3):
                entries = radio.recording_transition(episode, current, advance=True)['entries']
                assert len(entries) == 1
                current = entries[0]['occurrenceId']
                state = radio.recording_transition(episode, current)
                assert state['ok'] and radio.session.transition == changes
                expected = [(5 - changes, 5), (4 - changes, 5), (3 - changes, 5)]
                for view in (state, radio.status(), saved_view(radio.persistence.load(), active=True)):
                    assert [(b['decay_remaining'], b['decay_total'])
                            for b in view['directions'] if not b['active']] == expected
                assert state['menu_id'] == initial['menu_id']
                observations.append({'changes': changes, 'history_count': state['history_count'],
                                     'progress': expected})
            assert radio.listening.update(radio.session)
            caught_up = radio.status()
            assert caught_up['directions'][3]['id'] != initial['directions'][3]['id']
            assert radio.session.transition == 3
            assert 'transition' not in vars(radio.session.directions)
            for changes in range(4, 8):
                entries = radio.recording_transition(episode, current, advance=True)['entries']
                assert len(entries) == 1
                current = entries[0]['occurrenceId']
                assert radio.recording_transition(episode, current)['ok']
                assert radio.listening.update(radio.session)
                state = radio.status()
                progress = sorted((b['decay_remaining'], b['decay_total'])
                                  for b in state['directions'] if not b['active'])
                assert progress == [(1, 5), (2, 5), (3, 5)]
                observations.append({'changes': changes, 'history_count': state['history_count'],
                                     'progress': progress})
            assert state['history_count'] == 8
            deadlines = dict(radio.session.directions.decay)
            # Inject one controlled like into the private snapshot, then use
            # the production database reader and feedback/planning path.
            key = radio.session.heard[-1]['key']
            store.rec_model.record_feedback('like', key, 'like', reason='action',
                                            now=app.state.ctx.now_fn())
            assert radio.listening.feedback(radio.session)
            assert radio.listening.update(radio.session)
            assert radio.session.directions.feedback[key] == .45
            assert radio.session.directions.decay == deadlines
            radio._persist(radio.session)
            live = radio.status()
            restored = saved_view(radio.persistence.load(), active=True)
            for view in (live, restored):
                assert sorted((b['decay_remaining'], b['decay_total'])
                              for b in view['directions'] if not b['active']) == [(1, 5), (2, 5), (3, 5)]
            report_file('radio-decay.json').write_text(json.dumps({
                'initial': initial['directions'], 'observations': observations,
                'caught_up': caught_up['directions'],
                'song_eight_after_like': live['directions'], 'saved': restored['directions'],
                'dataset': 'Private actual-library snapshot; background scheduling held after first menu.'
            }, indent=2) + '\n')


def test_unplayable_radio_occurrence_on_actual_library(monkeypatch):
    from yt_playlist.core.music_api_contract import CreateMusicPlaylist, TrackSelection
    from yt_playlist.library.music_api_composition import music_api

    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, dict, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            radio = app.state.ctx.radio
            radio.stop()
            seeds = radio.seeds()['tracks'][:4]
            assert len(seeds) == 4
            playlist = music_api(app.state.ctx).create_playlist(CreateMusicPlaylist(
                name='Radio source failure check',
                tracks=[TrackSelection(track_id=t['recording_id']) for t in seeds]))
            started = radio.start(playlist_id=playlist['playlist_id'])
            first, failed, successor, _ = started['entries']
            episode = started['episode_id']
            assert radio.recording_transition(episode, first['occurrenceId'])['ok']
            assert radio.work.wait(30)
            skip = {'episode_id': episode, 'occurrence_id': failed['occurrenceId'], 'unplayed': True,
                    'unplayed_reason': 'media_unsupported'}
            continued = client.post('/radio/continue', json=skip).json()
            assert continued['ok'] and continued['entries'] == [successor]
            assert radio.session.position == 0
            assert client.post('/radio/continue', json=skip).json()['entries'] == [successor]
            assert radio.recording_transition(episode, successor['occurrenceId'])['ok']
            assert radio.work.wait(30)
            expected = [first['recordingKey'], failed['recordingKey'], successor['recordingKey']]
            assert [t['key'] for t in radio.session.heard] == [first['recordingKey'], successor['recordingKey']]
            for state in (radio.status(), saved_view(radio.persistence.load(), active=True)):
                assert [t['key'] for t in state['history']] == expected
                assert all(t['key'] != failed['recordingKey'] for b in state['directions'] for t in b['tracks'])
            saved_playlist = store.playlists.device_playlist(started['local_id'])
            reopened = PlaylistRadio(app.state.ctx)
            try:
                reopened.join()
                assert reopened.session.tracks[1]['unplayed']
                assert reopened.recording_transition(episode, failed['occurrenceId'],
                                                    advance=True, unplayed=True,
                                                    unplayed_reason='media_unsupported')['entries'] == [successor]
                assert reopened.session.position == 2
                assert failed['recordingKey'] not in reopened.session.starts
                assert [t['key'] for t in reopened.status()['history']] == expected
                assert store.playlists.device_playlist(started['local_id']) == saved_playlist
            finally:
                reopened.work.coordinator.call(reopened.stop_workers)
                if reopened.session:
                    reopened.session.candidates.close()
            report_file('radio-unplayable.json').write_text(json.dumps({
                'episode': episode, 'failed': failed, 'successor': successor,
                'history': expected, 'saved_occurrences': [row['id'] for row in saved_playlist['entries']],
                'restored_retry': True}, indent=2) + '\n')


def test_recording_radio_uses_the_ordinary_playlist_on_actual_library(monkeypatch):
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, dict, background_work=False)
        with TestClient(app, base_url='http://localhost'):
            radio = app.state.ctx.radio
            started = perf_counter()
            offer = radio.seeds()
            report['offer_ms'] = round((perf_counter() - started) * 1000, 2)
            assert offer['tracks']
            assert len({row['key'] for row in offer['tracks']}) == len(offer['tracks'])
            seed = offer['tracks'][0]
            started = perf_counter()
            session = radio.start(recording_key=seed['key'], menu_id=offer['menu_id'])
            report['start_ms'] = round((perf_counter() - started) * 1000, 2)
            assert session['ok'] and session['app_owned']
            first, = session['entries']
            assert first['recordingId'] == seed['recording_id']
            started = perf_counter()
            assert radio.recording_transition(session['episode_id'], first['occurrenceId'])['ok']
            report['first_playing_preview_ms'] = round((perf_counter() - started) * 1000, 2)
            started = perf_counter()
            continuation = radio.recording_transition(session['episode_id'], first['occurrenceId'], advance=True)
            report['continue_ms'] = round((perf_counter() - started) * 1000, 2)
            second, = continuation['entries']
            assert second['recordingId'] != first['recordingId']
            assert radio.recording_transition(session['episode_id'], first['occurrenceId'], advance=True)['entries'] == [second]
            saved = store.playlists.device_playlist(session['local_id'])
            assert [row['recording_id'] for row in saved['entries']] == [first['recordingId'], second['recordingId']]
            assert all('source_policy' not in row for row in saved['entries'])
            listens = store.conn.execute('SELECT count(*) FROM player_events').fetchone()[0]
            # A restart replaces the old process. Let its asynchronous stream
            # checkpoint finish before constructing a second controller on this store.
            assert radio.work.wait(30)

            def cold_planner(*args, **kwargs):
                raise AssertionError('A saved Radio successor must not load the catalog model')

            monkeypatch.setattr('yt_playlist.web.radio_session.RadioCandidates', cold_planner)
            reopened = PlaylistRadio(app.state.ctx)
            try:
                reopened.join()
                resumed = reopened.recording_resume(session['local_id'], session['episode_id'], 0)
                assert resumed['ok'] and resumed['entries'] == [first, second]
                started = perf_counter()
                assert reopened.recording_transition(
                    session['episode_id'], first['occurrenceId'], advance=True)['entries'] == [second]
                report['restored_saved_continue_ms'] = round((perf_counter() - started) * 1000, 2)
                assert not reopened.session.candidates.model_ready
                assert store.playlists.device_playlist(session['local_id']) == saved
                assert store.conn.execute('SELECT count(*) FROM player_events').fetchone()[0] == listens
            finally:
                reopened.work.coordinator.call(reopened.stop_workers)
                if reopened.session:
                    reopened.session.candidates.close()
            report['seed_recording'] = seed['recording_id']
            report['next_recording'] = second['recordingId']
            report['preview_tracks'] = sum(len(slot['tracks']) for slot in radio.session.directions.slots if slot)
        report_file('recording-radio.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, indent=2))


@pytest.mark.parametrize('evidence', ['radio_start', 'generated_play'])
def test_cached_discovery_novelty_refresh_on_actual_library(evidence):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        keys = [row[0] for row in store.conn.execute(
            'SELECT identity_key FROM recordings WHERE is_discovery=1')]
        facts = store.radio_catalog.rotation_facts(keys)
        new = [key for key, fact in facts.items() if not fact['heard'] and not fact['owned']]
        details = store.radio_catalog.recording_details(new)
        offered = [dict(track, option_id=f'issued-{index}', _radio_rotation_slot='new')
                   for index, track in enumerate(details.values())][:2]
        assert len(offered) == 2, 'The actual snapshot needs two playable, unheard Discovery recordings'
        now = int(time())
        candidates = RadioCandidates(store, now)
        try:
            candidates.retain(offered)
            assert all(track['_radio_fresh'] for track in offered)
            identities = [(track['option_id'], track['recording_id'], track['video_id']) for track in offered]
            first = offered[0]
            if evidence == 'radio_start':
                store.rec_ledger.record_recommendation_outcomes(
                    'radio-start', 'start', [first['key']], now, generated=True)
            else:
                account = next(account for account in store.accounts.get_accounts() if account.is_master)
                store.history.record_play_event(account.id, first['key'], first['video_id'], now, context_choice=True)
            assert candidates.refresh_metadata(offered)
            assert offered[0]['_radio_rotation'] == 'familiar'
            assert not offered[0]['_radio_fresh'] and offered[1]['_radio_fresh']
            assert [(track['option_id'], track['recording_id'], track['video_id']) for track in offered] == identities
            assert all(track['_radio_rotation_slot'] == 'new' for track in offered)
            assert not candidates.refresh_metadata(offered)
            report.update(evidence=evidence, recordings=[track['recording_id'] for track in offered])
            report_file('cached-radio-novelty.json').write_text(json.dumps(report, indent=2) + '\n')
        finally:
            candidates.close()
