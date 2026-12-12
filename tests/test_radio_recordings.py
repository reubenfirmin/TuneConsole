"""The ordinary Radio catalog selects recordings independently of audio storage."""
import json
import time
from threading import Event, Thread, current_thread, main_thread

import pytest

from tests.radio_session_support import wait_for_preparation
from tests.recommendation_support import publish_bundles
from tests.test_local_source_storage import snapshot
from yt_playlist.rec.radio_startup import _pick_startup, eligible_seeds, starter_tracks
from yt_playlist.repos import track_sources


def test_radio_starters_and_ranked_pool_include_unmatched_files_once(store, tmp_path):
    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    for index in range(2):
        store.tracks.upsert_track(f'video-{index}', f'Cloud song {index}', f'Artist {index}', duration_s=180)

    rows = store.radio_catalog.starter_library_tracks(600)
    assert len(rows) == len({row['recording_id'] for row in rows}) == 4
    assert sum(row['video_id'] is None for row in rows) == 2
    assert all(row['available'] != 0 for row in rows)
    assert {row['key'] for row in store.radio_catalog.fallback_tracks(16)} == {row['key'] for row in rows}
    selected, _, _ = starter_tracks(store, 20)
    assert {row['recording_id'] for row in selected} == {row['recording_id'] for row in rows}
    assert len(eligible_seeds(store, selected, 20)) == 4

    candidates = [{field: row[field] for field in ('key', 'video_id', 'local_id', 'title', 'artist')}
                  for row in rows]
    generation = publish_bundles(store, {'all': {'wheelhouse': candidates}}, now=20)
    ranked = store.radio_catalog.tuning_ranks(generation, 'home', 'wheelhouse', maximum_duration=600)
    assert [row['recording_id'] for row in ranked] == [row['recording_id'] for row in rows]
    hydrated = store.recommendations.hydrate_radio_ranks(ranked, generation)
    assert {row['local_id'] for row in hydrated if row['video_id'] is None} == {
        row['local_id'] for row in ranked if row['video_id'] is None}
    assert len(_pick_startup(selected, 4, [], lambda _: True, .5)) == 4

    missing = next(row for row in rows if row['local_id'])
    with store.conn:
        store.conn.execute('UPDATE track_sources SET local_present=0 WHERE id=?', (missing['id'],))
    remaining = store.radio_catalog.starter_library_tracks(600)
    assert {row['recording_id'] for row in remaining} == {
        row['recording_id'] for row in rows if row['recording_id'] != missing['recording_id']}
    assert len(eligible_seeds(store, selected, 21)) == 3


def test_on_air_tuning_keeps_local_and_youtube_sources_in_prepared_ranks(store, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from yt_playlist.core.db_writes import atomic_write
    from yt_playlist.rec import mode_inputs, radio_intensity
    from yt_playlist.rec.stored_radio import PreparedRadio
    from yt_playlist.repos import live_group_queries
    from yt_playlist.web.app import create_app

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    for index in range(8):
        store.tracks.upsert_track(f'video-{index}', f'Cloud song {index}',
                                  f'Artist {index}', duration_s=180)
    rows = store.radio_catalog.starter_library_tracks(600)
    candidates = [{field: row[field] for field in ('key', 'video_id', 'local_id', 'title', 'artist')}
                  for row in rows]
    with atomic_write(store):
        live_group_queries.ensure_scoped_rows(store.conn)
        group_id = live_group_queries.create_group(store.conn, {
            'name': 'Mixed sources', 'subtitle': 'Mixed sources',
            'rep_keys': [row['key'] for row in rows[:6]], 'display': True,
        }, 20)
        for row in rows:
            assert live_group_queries.advance(store.conn, row['recording_id'], None,
                destination=group_id, digest=None, cursor=0)
    head = store.taste_groups.head()
    bundles = {'all': {'wheelhouse': candidates}, '_meta': {'year_cuts': None},
               '_radio': {'generation': store.rec_model.content_generation()['generation'],
                          'members': {'all': [row['key'] for row in rows]}}}
    mode_inputs._group_prior(store, 20, head, bundles)
    radio_intensity.prepare(store, bundles['_radio'], {}, {})
    generation = publish_bundles(store, bundles, now=20)
    assert store.radio_catalog.grouped_pool_counts(generation)

    hydrated = []
    original = PreparedRadio.hydrate_tuning_ranks

    def observe_hydration(self, ranks):
        tracks = original(self, ranks)
        hydrated.extend(tracks)
        return tracks

    monkeypatch.setattr(PreparedRadio, 'hydrate_tuning_ranks', observe_hydration)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        seed = next(row for row in rows if row['local_id'])
        started = radio.start(recording_key=seed['key'])
        assert started['ok'] and started['entries'][0]['source'] == 'local'
        assert radio.work.wait(10)
        assert radio.session and radio.session.candidates.lazy_modes, (
            radio.session.app_owned if radio.session else None,
            radio.session.candidates.cluster_members if radio.session else None,
            radio.session.candidates.lazy_modes if radio.session else None)
        assert radio.rotate_recording(started['episode_id'],
                                      started['entries'][0]['occurrenceId'])['ok']
        assert radio.work.wait(10)
        # This source-parity check has no audio measurements. Both admits
        # unknown tracks; missing evidence cannot qualify them as Chill.
        assert radio.tune({'comfort': 1, 'theme': .5, 'energy': .5})['ok']
        assert radio.work.wait(10)
        plan = radio.session.candidates
        assert plan._tuning_read
        with plan.prepared.planning_read():
            plan.tuning_inputs([seed], 20)
            ranks = plan.prepared.tuning_ranks('membership', energy=True, include_fresh=True,
                                              maximum_duration=plan.maximum_length)
            assert {row['recording_id'] for row in ranks} == {row['recording_id'] for row in rows}
            # Both files share the sounding artist, so ordinary artist spacing
            # can correctly choose only cloud songs. Verify the common ranks
            # and hydration population without imposing a storage quota on picks.
            plan.prepared.hydrate_tuning_ranks(ranks)
            heads = plan.tuned_heads([seed], seed, {seed['key']}, {}, mix_position=0)
            assert heads and all(track['key'] != seed['key'] for track in heads)
    assert any(track['local_id'] and not track['video_id'] for track in hydrated), hydrated
    assert any(track['video_id'] and not track['local_id'] for track in hydrated), hydrated


def test_radio_offer_uses_the_normal_selector_without_prepending_files(store, monkeypatch):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app

    app = create_app(store, dict, background_work=False)
    offer = {'tracks': [{'recording_id': 42, 'title': 'Chosen by Radio'}], 'menu_id': 'ordinary-offer'}
    with TestClient(app, base_url='http://localhost') as client:
        monkeypatch.setattr(app.state.ctx.radio, 'seeds', lambda: offer)
        assert client.get('/radio/seeds').json() == offer


def test_automatic_seed_rest_combines_local_and_youtube_listens_of_one_recording(store, tmp_path):
    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    selected, rested = store.radio_catalog.starter_library_tracks(600)
    now = 1796299200
    with store.conn:
        source = track_sources.create(store.conn, selected['recording_id'], 'verified-copy',
            None, selected['title'], selected['artist'])
        track_sources.save_to_library(store.conn, [source], 11)
        track_sources.write_field(store.conn, source, 'duration_s', 180)
    offered, _, _ = starter_tracks(store, now)
    assert {row['key'] for row in offered} == {selected['key'], rested['key']}
    account = store.accounts.upsert_account('listener', None, True)
    assert store.history.record_local_listen(selected['local_id'], '5b637767-fb99-48f2-8203-69ad4193c65e',
        '258079d4-55a9-425c-b38c-15dd2076de27',
        120, True, True, now - 2 * 86400, 'UTC')
    assert store.history.record_play_event(account, selected['key'], 'verified-copy', now - 86400,
                                           source_timezone='UTC', context_choice=True)

    assert store.radio_catalog.seed_listening_counts([selected['key']], now, days=7) == {selected['key']: 2}
    assert [row['key'] for row in starter_tracks(store, now)[0]] == [rested['key']]
    assert [row['key'] for row in eligible_seeds(store, offered, now, automatic=True)] == [rested['key']]
    assert {row['key'] for row in eligible_seeds(store, offered, now)} == {selected['key'], rested['key']}

    # Losing either available copy cannot turn the same recording into a fresh
    # starter. Its actual listening belongs to the recording, not its storage.
    with store.conn:
        store.conn.execute('UPDATE track_sources SET local_present=0 WHERE id=?', (selected['id'],))
    assert [row['key'] for row in eligible_seeds(store, offered, now, automatic=True)] == [rested['key']]
    assert len(eligible_seeds(store, offered, now)) == 2


@pytest.mark.parametrize('address', ['recording_key', 'seed_video_id'])
def test_stale_starter_launch_rechecks_listening_but_explicit_song_stays_playable(store, tmp_path, address):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    selected = store.radio_catalog.starter_library_tracks(600)[0]
    with store.conn:
        source = track_sources.create(store.conn, selected['recording_id'], 'verified-copy',
            None, selected['title'], selected['artist'])
        track_sources.save_to_library(store.conn, [source], 11)
        track_sources.write_field(store.conn, source, 'duration_s', 180)
    now = 1796299200
    app = create_app(store, dict, now_fn=lambda: now, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        offer = radio.seeds()
        assert selected['key'] in {row['key'] for row in offer['tracks']}
        account = store.accounts.upsert_account('listener', None, True)
        store.history.import_listening_events(account, [
            (selected['key'], 'verified-copy', now - 86400),
            (selected['key'], 'verified-copy', now - 2 * 86400),
        ], source_timezone='UTC')
        request = {address: selected['key'] if address == 'recording_key' else 'verified-copy'}
        with pytest.raises(ValueError, match='currently playable'):
            radio.start(menu_id=offer['menu_id'], **request)
        assert radio.session is None
        assert not radio.state()['active']
        assert selected['key'] not in {row['key'] for row in radio.seeds()['tracks']}

        started = radio.start(**request)
        assert started['ok'] and started['app_owned']
        assert started['entries'][0]['recordingId'] == selected['recording_id']
        assert radio.work.wait(10)


def test_radio_recording_survives_source_loss_without_a_second_candidate(store, tmp_path):
    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    original = store.radio_catalog.starter_library_tracks(600)
    selected = original[0]
    with store.conn:
        youtube_source = track_sources.create(store.conn, selected['recording_id'], 'verified-copy',
            None, selected['title'], selected['artist'])
        track_sources.save_to_library(store.conn, [youtube_source], 11)
        track_sources.write_field(store.conn, youtube_source, 'duration_s', 1)

    offered, _, _ = starter_tracks(store, 12)
    assert len(offered) == len(original) == 2
    assert {row['recording_id'] for row in offered} == {row['recording_id'] for row in original}
    with store.conn:
        store.conn.execute('UPDATE track_sources SET local_present=0 WHERE id=?', (selected['id'],))
    current = eligible_seeds(store, offered, 13)
    surviving = next(row for row in current if row['recording_id'] == selected['recording_id'])
    assert surviving['key'] == selected['key'] and surviving['video_id'] == 'verified-copy'
    assert len(current) == 2
    with store.conn:
        track_sources.write_field(store.conn, youtube_source, 'available', 0)
    assert len(eligible_seeds(store, offered, 14)) == 1
    assert store.conn.execute('SELECT identity_key FROM recordings WHERE id=?',
                              (selected['recording_id'],)).fetchone()[0] == selected['key']


def test_normal_radio_planner_continues_between_unmatched_recordings(store, tmp_path):
    from yt_playlist.rec.radio_candidates import RadioCandidates
    from yt_playlist.rec.radio_directions import RadioDirections
    from yt_playlist.rec.radio_policy import CandidateView, RadioPolicy

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    model = RadioCandidates(store, 20)
    try:
        seeds = model.seed_offer(16)
        assert len(seeds) == len({t['key'] for t in seeds}) == 2
        assert all(t['video_id'] is None for t in seeds)
        assert None not in model.by_video
        seed, other = seeds
        assert model.next_track([seed])['key'] == other['key']
        directions = RadioDirections(model, seed)
        directions.update([seed], [], 0, force=True)
        branch = directions.slots[directions.active]
        assert [t['key'] for t in branch['tracks']] == [other['key']]
        view = CandidateView(model, directions, (seed,), frozenset(), frozenset())
        assert RadioPolicy(store, lambda: 21).next_track(view)['key'] == other['key']
        model._load(model.cluster_for(seed))
        assert set(model.by_key) == {t['key'] for t in seeds}
    finally:
        model.close()


def test_restored_radio_keeps_every_recording_without_a_video(store):
    from types import SimpleNamespace
    from yt_playlist.rec.radio_restored import RestoredCandidates

    tracks = [{'key': 'one', 'video_id': None}, {'key': 'two', 'video_id': None}]
    retained = []
    model = SimpleNamespace(retain=retained.extend)
    restored = RestoredCandidates(store, lambda: 20, {}, lambda *a, **kw: model)
    restored.retain(tracks)
    assert set(restored.by_key) == {'one', 'two'}
    assert restored.by_video == {}
    restored.planning_model()
    assert retained == tracks


def test_ordinary_radio_transport_persists_and_continues_local_recordings(store, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        updates = []
        update = radio.listening.prepare_direction

        def observe_update(session, slot, *, force=False, **kwargs):
            updates.append((slot, session.heard[-1]['key'] if session.heard else None, force))
            return update(session, slot, force=force, **kwargs)

        monkeypatch.setattr(radio.listening, 'prepare_direction', observe_update)
        offer = radio.seeds()
        seed = offer['tracks'][0]
        started = radio.start(recording_key=seed['key'], menu_id=offer['menu_id'])
        assert started['ok'] and started['app_owned']
        assert started['entries'][0]['recordingId'] == seed['recording_id']
        assert started['entries'][0]['source'] == 'local'
        wait_for_preparation(radio)
        assert radio.session.candidates.model_ready
        assert any(branch['tracks'] for branch in radio.status()['directions'])
        assert radio.session.position == -1
        assert radio.session.heard == []
        episode = started['episode_id']
        occurrence = started['entries'][0]['occurrenceId']
        assert radio.rotate_recording(episode, occurrence)['ok']
        assert radio.session.transition == 0
        wait_for_preparation(radio)
        assert radio.session.candidates.model_ready
        assert any(radio.session.directions.slots)
        assert set(radio.session.starts) == {seed['key']}
        # The application slot determines the current song independently of
        # output observations; initial preparation already runs before it.
        assert radio.session.directions.observed_plays == 1
        assert {slot for slot, _, _ in updates} == {0, 1, 2, 3}
        assert all(heard in {None, seed['key']} and not force for _, heard, force in updates)
        assert any(heard == seed['key'] for _, heard, _ in updates)
        continued = radio.recording_transition(episode, occurrence, advance=True)
        assert len(continued['entries']) == 1
        assert continued['entries'][0]['recordingId'] != seed['recording_id']
        assert radio.recording_transition(episode, occurrence, advance=True)['entries'] == continued['entries']
        assert radio.rotate_recording(episode, continued['entries'][0]['occurrenceId'])['ok']
        assert radio.session.transition == 1
        assert radio.rotate_recording(episode, continued['entries'][0]['occurrenceId'])['ok']
        assert radio.session.transition == 1
        wait_for_preparation(radio)
        assert any(heard == continued['entries'][0]['recordingKey'] for _, heard, _ in updates)
        assert all(not force for _, _, force in updates)
        saved, _ = store.radio_checkpoints.load()
        assert len(saved['tracks']) == 3
        assert saved['tracks'][0]['key'] == seed['key']
        assert saved['tracks'][1]['key'] == continued['entries'][0]['recordingKey']
        assert saved['tracks'][2]['key'] == seed['key']
        assert {t['key'] for t in saved['tracks']} == {t['key'] for t in radio.session.tracks}
        assert store.conn.execute('SELECT account_id FROM radio_sessions WHERE selected=1').fetchone()[0] is None
        assert all(row[0] is None for row in store.conn.execute('SELECT video_id FROM radio_queue_items'))


def test_recording_radio_retries_a_transition_deferred_by_stream_fill(store, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    for index in range(18):
        store.tracks.upsert_track(f'preview-{index}', f'Preview {index}',
                                  f'Preview artist {index}', duration_s=180)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        started = radio.start(recording_key=radio.seeds()['tracks'][0]['key'])
        assert started['ok'] and radio.work.wait(10)
        episode, first = started['episode_id'], started['entries'][0]['occurrenceId']
        assert radio.rotate_recording(episode, first)['ok']
        wait_for_preparation(radio)
        held, allow_fill, caught_up = Event(), Event(), Event()
        prepare = radio.listening.prepare_direction
        published = radio.direction_jobs.published
        held_once, completed = False, []

        def hold_completed(session, slot, **kwargs):
            nonlocal held_once
            result = prepare(session, slot, **kwargs)
            if slot == session.directions.active and not held_once:
                held_once = True
                held.set()
                assert allow_fill.wait(10)
            return result

        def observe_publication(session, slot):
            published(session, slot)
            if slot == session.directions.active and session.transition == 1:
                completed.append([track['key'] for track in session.directions.slots[slot]['tracks']])
                caught_up.set()

        monkeypatch.setattr(radio.listening, 'prepare_direction', hold_completed)
        monkeypatch.setattr(radio.direction_jobs, 'published', observe_publication)
        try:
            radio.work.command(lambda: radio._schedule_recording_directions(radio.session))
            assert held.wait(5)
            second, = radio.recording_transition(episode, first, advance=True)['entries']
            assert radio.rotate_recording(episode, second['occurrenceId'])['ok']
            assert radio.rotate_recording(episode, second['occurrenceId'])['ok']
            assert radio.session.transition == 1
            assert not caught_up.is_set()
            allow_fill.set()
            assert caught_up.wait(10), 'Completed refill must publish without another song change'
            assert completed[0] and second['recordingKey'] not in completed[0]
            wait_for_preparation(radio)
            assert radio.session.transition == 1
            assert radio.session.directions.context[0][-1] == second['recordingKey']
            assert not radio.session.directions.filling
            saved, _ = store.radio_checkpoints.load()
            assert saved['transition'] == 1
            assert saved['heard'][-1]['key'] == second['recordingKey']
        finally:
            allow_fill.set()
            radio.stop()
            assert radio.work.wait(10)

        runs = [row for row in radio.work.executions.records() if row['job'] == 'radio_preview_refill']
        assert any(row['status'] == 'completed' and 'transition=1' in row['result'] for row in runs)
        assert all(f'episode={episode}' in row['result'] and 'queue_wait=' in row['result']
                   and 'prepare_publish=' in row['result'] for row in runs)


def test_radio_unplayable_occurrence_continues_without_a_false_listen(store, tmp_path):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app
    from yt_playlist.web.radio_projection import saved_view

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        seed = radio.seeds()['tracks'][0]
        started = radio.start(recording_key=seed['key'])
        assert radio.work.wait(10)
        data = {'episode_id': started['episode_id'], 'occurrence_id': started['entries'][0]['occurrenceId'],
                'unplayed': True, 'unplayed_reason': 'Radio occurrence has no playable source'}
        assert not client.post('/radio/continue', json={**data, 'occurrence_id': 999999}).json()['ok']
        continued = client.post('/radio/continue', json=data).json()
        if not continued['ok']:
            wait_for_preparation(radio)
            continued = client.post('/radio/continue', json=data).json()
        assert continued['ok'] and len(continued['entries']) == 1
        assert radio.session.position == -1
        assert not radio.session.heard and not radio.session.starts
        assert [t['key'] for t in radio.status()['history']] == [seed['key']]
        assert client.post('/radio/continue', json=data).json()['entries'] == continued['entries']
        playlist = store.playlists.device_playlist(started['local_id'])
        assert len(playlist['entries']) == 2
        radio.work.command(lambda: None)
        saved = radio.persistence.load()
        assert saved['tracks'][0]['unplayed']

        next_occurrence = continued['entries'][0]['occurrenceId']
        assert radio.rotate_recording(started['episode_id'], next_occurrence)['ok']
        wait_for_preparation(radio)
        for state in (radio.status(), saved_view(radio.persistence.load(), active=True)):
            assert state['position'] == 1
            assert [t['key'] for t in state['history']] == [seed['key'], continued['entries'][0]['recordingKey']]
            assert all(seed['key'] != t['key'] for b in state['directions'] for t in b['tracks'])
        assert seed['key'] not in radio.session.starts
        assert [t['key'] for t in radio.session.heard] == [continued['entries'][0]['recordingKey']]
        # A late duplicate skip is idempotent, including after the successor starts.
        assert client.post('/radio/continue', json=data).json()['entries'] == continued['entries']
        assert store.playlists.device_playlist(started['local_id']) == playlist
        assert radio.session.position == 1


def test_radio_continuation_reuses_append_when_checkpoint_write_fails(store, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    for index in range(4):
        store.tracks.upsert_track(f'checkpoint-{index}', f'Song {index}', f'Artist {index}', duration_s=180)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        seed = store.radio_catalog.starter_library_tracks(600)[0]
        started = radio.start(recording_key=seed['key'])
        assert radio.work.wait(10)
        episode = started['episode_id']
        occurrence = started['entries'][0]['occurrenceId']
        assert radio.rotate_recording(episode, occurrence)['ok']
        wait_for_preparation(radio)
        monkeypatch.setattr(radio.recordings, 'schedule_directions', lambda _: None)
        original_persist = radio._persist
        allow_persist = False

        def fail_until_recovery(session):
            if not allow_persist and len(session.tracks) == 4:
                raise OSError('checkpoint unavailable after playlist append')
            return original_persist(session)

        monkeypatch.setattr(radio, '_persist', fail_until_recovery)
        # Appending is now background work after the successor starts. Simulate
        # its completed write with a lost checkpoint, then retry continuation.
        radio.recordings.fill_forward(radio.session, 1)
        with pytest.raises(OSError, match='checkpoint unavailable'):
            radio._persist(radio.session)
        assert radio.work.wait(10)
        playlist = store.playlists.device_playlist(started['local_id'])
        assert len(playlist['entries']) == 4
        saved, _ = store.radio_checkpoints.load()
        assert len(saved['tracks']) == 3
        allow_persist = True

        # A new worker can load the older checkpoint. The same request must
        # return the committed successor without appending another occurrence.
        radio.session.tracks = radio.session.tracks[:3]
        continued = radio.recording_transition(episode, occurrence, advance=True)
        assert continued['ok'] and len(continued['entries']) == 1
        assert continued['entries'][0]['occurrenceId'] == playlist['entries'][1]['id']
        assert store.playlists.device_playlist(started['local_id']) == playlist
        assert radio.rotate_recording(episode, continued['entries'][0]['occurrenceId'])['ok']
        assert radio.work.wait(10)
        saved, _ = store.radio_checkpoints.load()
        assert len(saved['tracks']) == 4


def test_recording_radio_recovers_initial_streams_after_transient_planning_failure(store, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        seed = radio.seeds()['tracks'][0]
        original = radio.listening.prepare_direction
        attempts = []
        planned = Event()

        def fail_once(session, slot, **kwargs):
            assert radio.work.coordinator.current
            attempts.append(slot)
            if slot == session.directions.active and attempts.count(slot) == 1:
                raise RuntimeError('temporary planner failure')
            result = original(session, slot, **kwargs)
            if slot == session.directions.active:
                planned.set()
            return result

        monkeypatch.setattr(radio.listening, 'prepare_direction', fail_once)
        started = radio.start(recording_key=seed['key'])
        assert started['ok'] and started['app_owned']
        radio.rotate_recording(started['episode_id'], started['entries'][0]['occurrenceId'])
        assert planned.wait(10)
        assert radio.work.wait(10)
        radio.work.command(lambda: None)
        assert not radio.work.coordinator.current
        radio.prepare()
        radio.join()
        assert radio.session.monitoring
        assert any(branch['tracks'] for branch in radio.status()['directions'])
        assert attempts.count(radio.session.directions.active) > 1
        radio.stop()
        assert radio.work.wait(10)


def test_recording_radio_prepares_streams_without_any_playback_report(store, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        seed = radio.seeds()['tracks'][0]
        original = radio.listening.prepare_direction
        plans = []

        def counted_plan(session, slot, **kwargs):
            plans.append(slot)
            return original(session, slot, **kwargs)

        monkeypatch.setattr(radio.listening, 'prepare_direction', counted_plan)
        started = radio.start(recording_key=seed['key'])
        assert started['ok'] and started['position'] == -1
        wait_for_preparation(radio)
        state = radio.status()
        assert state['active'] and state['position'] == -1
        assert any(branch['tracks'] for branch in state['directions'])
        assert radio.session.heard == []
        assert set(plans) == {0, 1, 2, 3}
        assert radio.rotate_recording(started['episode_id'], started['entries'][0]['occurrenceId'])['ok']
        wait_for_preparation(radio)
        assert set(plans) == {0, 1, 2, 3}
        assert any(branch['tracks'] for branch in radio.status()['directions'])
        radio.stop()
        assert radio.work.wait(10)


@pytest.mark.parametrize('planning', ['delayed', 'failed'])
def test_application_rotation_immediately_removes_current_song_from_up_next(
        store, tmp_path, monkeypatch, planning):
    from copy import deepcopy
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app
    from yt_playlist.web.radio_projection import saved_view

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        seed = radio.seeds()['tracks'][0]
        started = radio.start(recording_key=seed['key'])
        assert started['ok']
        episode = started['episode_id']
        first = started['entries'][0]['occurrenceId']
        assert radio.rotate_recording(episode, first)['ok']
        wait_for_preparation(radio)
        second = radio.recording_transition(episode, first, advance=True)['entries'][0]
        before = radio.status()
        assert second['recordingKey'] in [track['key'] for branch in before['directions'] for track in branch['tracks']]
        planned = deepcopy(radio.session.directions.slots)
        attempted, release = Event(), Event()
        original = radio.listening.prepare_direction

        def pending_update(*args, **kwargs):
            attempted.set()
            if planning == 'failed':
                raise RuntimeError('Controlled background planner failure')
            assert release.wait(10)
            return original(*args, **kwargs)

        monkeypatch.setattr(radio.listening, 'prepare_direction', pending_update)
        try:
            rotated = radio.rotate_recording(episode, second['occurrenceId'])
            assert rotated['ok'] and attempted.wait(5)
            radio.work.command(lambda: None)
            current = second['recordingKey']
            for state in (radio.status(), saved_view(radio.persistence.load(), active=True)):
                assert state['position'] == 1
                assert state['tracks'][state['position']]['key'] == current
                assert current in [track['key'] for track in state['history']]
                assert all(current != track['key'] for branch in state['directions'] for track in branch['tracks'])
            # Showing the rotated state does not change the cached plan.
            assert radio.session.directions.slots == planned
            if planning == 'failed':
                assert radio.work.wait(5)
            branch = next(branch for branch in planned if branch and any(t['key'] == current for t in branch['tracks']))
            playlist = store.playlists.device_playlist(radio.session.local_id)
            stale = radio.select(branch['id'], before['menu_id'], recording_key=current)
            assert not stale['ok'] and stale['stale']
            assert stale['position'] == 1
            assert store.playlists.device_playlist(radio.session.local_id) == playlist
            assert radio.session.directions.slots == planned
        finally:
            monkeypatch.setattr(radio.listening, 'prepare_direction', original)
            release.set()
            assert radio.work.wait(10)


def test_application_rotation_proceeds_while_initial_streams_are_planning(
        store, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        seed = radio.seeds()['tracks'][0]
        original = radio.listening.prepare_direction
        planning = Event()
        release = Event()
        rotated = Event()
        result = {}

        def delayed_plan(*args, **kwargs):
            planning.set()
            assert release.wait(10), 'controlled planner was not released'
            return original(*args, **kwargs)

        monkeypatch.setattr(radio.listening, 'prepare_direction', delayed_plan)
        started = radio.start(recording_key=seed['key'])
        assert started['ok'] and not release.is_set()
        occurrence = started['entries'][0]['occurrenceId']

        def rotate():
            result.update(radio.rotate_recording(started['episode_id'], occurrence))
            rotated.set()

        rotation = Thread(target=rotate)
        rotation.start()
        try:
            assert planning.wait(5)
            assert rotated.wait(3.5), 'application rotation waited for stream planning'
            assert result['ok']
        finally:
            release.set()
            rotation.join(10)
            assert not rotation.is_alive()
            wait_for_preparation(radio)
        assert any(branch['tracks'] for branch in radio.status()['directions'])


@pytest.mark.parametrize('replace_session', [False, True])
def test_recording_radio_cancels_failed_stream_planning_on_stop_or_new_start(
        store, tmp_path, monkeypatch, replace_session):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        seeds = radio.seeds()['tracks'][:2]
        original = radio.listening.prepare_direction
        failed = Event()
        attempts = []

        def unavailable(session, slot, **kwargs):
            attempts.append(session.episode_id)
            failed.set()
            raise RuntimeError('temporary planner failure')

        monkeypatch.setattr(radio.listening, 'prepare_direction', unavailable)
        first = radio.start(recording_key=seeds[0]['key'])
        assert first['ok']
        radio.rotate_recording(first['episode_id'], first['entries'][0]['occurrenceId'])
        assert failed.wait(5)
        first_session = radio.session
        if replace_session:
            monkeypatch.setattr(radio.listening, 'prepare_direction', original)
            second = radio.start(recording_key=seeds[1]['key'])
            assert second['ok'] and second['episode_id'] != first['episode_id']
            radio.rotate_recording(second['episode_id'], second['entries'][0]['occurrenceId'])
        else:
            assert radio.stop()['ok']
        assert radio.work.wait(10)
        assert attempts and set(attempts) == {first['episode_id']}
        assert not first_session.directions.pending
        assert not first_session.directions_worker_active
        if replace_session:
            wait_for_preparation(radio)
            assert any(branch['tracks'] for branch in radio.status()['directions'])
        else:
            assert not radio.status()['active']


def test_on_air_and_mix_launch_while_radio_planning_is_unavailable(store, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    store.settings.set_setting('onboard_listening_format', 'radio')
    # This exercises launch with an unavailable planner, after earning access.
    # The two-recording fixture does not satisfy new-user journey readiness.
    store.rec_proposals.put_proposals('listening_choices', {
        'home_format': {'episodes': {'radio': 1}}}, 10)

    def unavailable(*args, **kwargs):
        raise RuntimeError('Controlled background planning failure')

    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        offer = app.state.ctx.radio.seeds()
        seed = offer['tracks'][0]
        monkeypatch.setattr('yt_playlist.web.radio_session.RadioCandidates', unavailable)
        monkeypatch.setattr('yt_playlist.web.radio_recording_playback.RadioCandidates', unavailable)
        start_response = client.post('/radio/start', json={'recording_key': seed['key'],
            'menu_id': offer['menu_id'],
            'launch_id': 'foreground-on-air-without-planning'})
        assert start_response.status_code == 200, start_response.text
        started = start_response.json()
        assert started['ok'] and started['app_owned']
        assert started['entries'][0]['recordingId'] == seed['recording_id']
        assert started['entries'][0]['source'] == 'local'
        assert not app.state.ctx.radio.session.candidates.model_ready

        generated = client.post('/home/generate', headers={'HX-Request': 'true'}, data={
            'name': 'A mix', 'tracks': json.dumps([{'recording_id': seed['recording_id']}]),
            'mix_card': '1', 'launch_id': 'foreground-mix-without-planning',
        })
        assert generated.status_code == 200, generated.text
        assert generated.headers['X-Mix-Playback'] == '1'
        entry, = generated.json()['entries']
        assert entry['recordingId'] == seed['recording_id'] and entry['source'] == 'local'


def test_playback_handoff_stops_only_its_original_on_air_session(store, tmp_path, caplog):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        seeds = radio.seeds()['tracks'][:2]
        first = radio.start(recording_key=seeds[0]['key'])
        second = radio.start(recording_key=seeds[1]['key'])
        assert first['episode_id'] != second['episode_id']
        caplog.clear()
        caplog.set_level('INFO', logger='yt_playlist.web.radio_state')
        late = client.post('/radio/stop', json={'episode_id': first['episode_id']}).json()
        assert late['ok'] and late['active'] and late['episode_id'] == second['episode_id']
        assert not [record for record in caplog.records if record.message.startswith('Radio stopped:')]
        stopped = client.post('/radio/stop', json={'episode_id': second['episode_id']}).json()
        assert stopped['ok'] and not stopped['active'] and stopped['stopped']
        message, = [record.message for record in caplog.records if record.message.startswith('Radio stopped:')]
        assert 'reason=playback_handoff' in message
        assert 'episode=' + second['episode_id'] in message
        assert 'local_playlist=' + str(second['local_id']) in message
        assert not radio.recording_transition(second['episode_id'], second['entries'][0]['occurrenceId'],
                                              advance=True)['ok']
        assert not client.get('/radio/status').json()['active']


def test_missing_radio_playlist_records_why_the_session_stopped(store, tmp_path, monkeypatch, caplog):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        seed = radio.seeds()['tracks'][0]
        started = radio.start(recording_key=seed['key'])
        monkeypatch.setattr(store.playlists, 'device_playlist', lambda _playlist_id: None)
        with caplog.at_level('INFO', logger='yt_playlist.web.radio_state'):
            radio.recordings.reconcile(radio.session)
        assert radio.status()['stopped'] and not radio.status()['active']
        message, = [record.message for record in caplog.records if record.message.startswith('Radio stopped:')]
        assert 'reason=missing_device_playlist' in message
        assert 'episode=' + started['episode_id'] in message
        assert 'local_playlist=' + str(started['local_id']) in message
        assert 'position=-1 phase=playing' in message


def test_playback_handoff_can_leave_a_restored_stopped_deleted_radio_playlist(store, tmp_path, caplog):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        started = radio.start(recording_key=radio.seeds()['tracks'][0]['key'])
        assert radio.stop(episode_id=started['episode_id'])['stopped']
        assert radio.work.wait(10)
        assert store.playlists.remove_playlist(started['local_id'])
        # After restart the browser can retain this stopped queue. Rejoining
        # its checkpoint cannot republish a playlist that GC has removed.
        radio.session = None
        radio.persistence.last_saved = None
        caplog.clear()
        radio.join()
        assert radio.session.stopped_by_user
        assert 'Could not restore the saved Radio Session' not in caplog.text
        response = client.post('/radio/stop', json={'episode_id': started['episode_id']})
        assert response.status_code == 200
        assert response.json()['ok'] and response.json()['stopped']
        assert client.post('/radio/stop').json()['ok']


def test_mirror_account_does_not_break_on_air_checkpoint_or_playback_handoff(store, tmp_path):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    account = store.accounts.upsert_account('main', None, True)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        seed = radio.seeds()['tracks'][0]
        started = radio.start(recording_key=seed['key'])
        playlist_id = started['local_id']
        # Mirror reconciliation assigns an account to the local playlist while
        # Radio still owns an accountless session and app playlist scope.
        assert store.playlists.repository.choose_mirror_account(playlist_id, account)
        assert store.radio_checkpoints.repository.checkpoint_facts()['header']['local_playlist_id'] == playlist_id

        stopped = client.post('/radio/stop', json={'episode_id': started['episode_id']})
        assert stopped.status_code == 200
        assert stopped.json()['ok'] and stopped.json()['stopped']
        assert radio.work.wait(5)
        saved, _ = store.radio_checkpoints.load()
        assert saved['local_id'] == playlist_id and saved['stopped']


def test_generated_collection_keeps_active_on_air_mirror_across_restart_gap(store, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from tests.conftest import FakeClient
    from yt_playlist.library import generated_acquisition as playlist_generated
    from yt_playlist.composition.worker_composition import collection_commands
    from yt_playlist.web.app import create_app

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    account = store.accounts.upsert_account('main', None, True)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        seed = radio.seeds()['tracks'][0]
        started = radio.start(recording_key=seed['key'])
        local_id = started['local_id']
        repo = store.playlists.repository
        remote = 'PL_ON_AIR_MIRROR'
        marker = 'radio-mirror-test'
        # Saving the initial successors changes the playlist revision.
        # Finish that write before attaching the test mirror to the queue.
        wait_for_preparation(radio)
        revision = repo.mirror_state(local_id)['local_revision']
        assert repo.choose_mirror_account(local_id, account)
        assert repo.set_mirror_attempt(local_id, revision, {'kind': 'create', 'marker': marker})
        assert repo.link_mirror(local_id, account, remote, marker)
        assert repo.confirm_mirror(local_id, {'local_revision': revision, 'items': []}, attempt_marker=marker)
        assert any(p.id == local_id for p in store.playlists.get_quarantined_playlists())

        protected = collection_commands(app.state.ctx.rec_worker).protected_playlists
        assert remote in protected()
        assert playlist_generated.gc_generated_playlists(
            store, {account: FakeClient()}, app.state.ctx.now_fn(), protected_playlists=protected) == []
        assert store.playlists.get_playlist(local_id) is not None

        # GC also runs before Radio has joined its saved episode after restart.
        monkeypatch.setattr(radio, 'collection_protected_playlist', lambda: None)
        assert remote in protected()
        radio.stop(episode_id=started['episode_id'])
        assert radio.work.wait(5)
        assert remote not in protected()


@pytest.mark.parametrize('rotated_before_change', [False, True])
def test_recording_metadata_change_cannot_block_playback_or_handoff(store, tmp_path, rotated_before_change):
    from fastapi.testclient import TestClient
    from yt_playlist.core.db_writes import atomic_write
    from yt_playlist.web.app import create_app

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        seed = radio.seeds()['tracks'][0]
        started = radio.start(recording_key=seed['key'])
        occurrence = started['entries'][0]['occurrenceId']
        if rotated_before_change:
            assert radio.rotate_recording(started['episode_id'], occurrence)['ok']
            wait_for_preparation(radio)
        # Enrichment can correct the title/artist identity during playback.
        # The saved occurrence still belongs to the same recording.
        renamed = 'corrected title|corrected artist'
        with atomic_write(store):
            store.conn.execute('UPDATE recordings SET identity_key=? WHERE id=?', (renamed, seed['recording_id']))
        if not rotated_before_change:
            assert radio.rotate_recording(started['episode_id'], occurrence)['ok']
            wait_for_preparation(radio)
        assert any(branch['tracks'] for branch in radio.status()['directions'])
        stopped = client.post('/radio/stop', json={'episode_id': started['episode_id']})
        assert stopped.status_code == 200
        assert stopped.json()['ok'] and not stopped.json()['active']
        saved, _ = store.radio_checkpoints.load()
        assert saved['tracks'][0]['recording_id'] == seed['recording_id']
        assert saved['tracks'][0]['key'] == renamed
        restarted = radio.start(recording_key=renamed)
        assert restarted['ok'] and restarted['active']
        assert restarted['entries'][0]['recordingId'] == seed['recording_id']


def test_radio_history_resumes_the_saved_occurrence_in_the_same_session(store, tmp_path):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        started = radio.start(recording_key=store.radio_catalog.starter_library_tracks(600)[0]['key'])
        first, = started['entries']
        assert radio.rotate_recording(started['episode_id'], first['occurrenceId'])['ok']
        wait_for_preparation(radio)
        second, = radio.recording_transition(started['episode_id'], first['occurrenceId'], advance=True)['entries']
        radio.rotate_recording(started['episode_id'], second['occurrenceId'])
        wait_for_preparation(radio)
        before = store.playlists.device_playlist(started['local_id'])
        request = {'playlist_id': started['local_id'], 'episode_id': started['episode_id'], 'position': 0}
        resumed = client.post('/radio/resume', json=request).json()
        assert resumed['ok'] and resumed['episode_id'] == started['episode_id']
        assert resumed['entries'][:2] == [first, second]
        assert len(resumed['entries']) == len(before['entries']) == 3
        for invalid in ({'episode_id': 'previous-session'}, {'position': len(before['entries'])}, {'position': -1}):
            assert client.post('/radio/resume', json={**request, **invalid}).json() == {'ok': False}
        assert store.playlists.device_playlist(started['local_id']) == before
        assert store.history.listening_window_plays(0, 10**12) == []


def test_recording_radio_reopens_without_recreating_or_appending_twice(store, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app
    from yt_playlist.web.radio_session import PlaylistRadio

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        seed = store.radio_catalog.starter_library_tracks(600)[0]
        with radio.launch_request('recording-radio-retry') as launch:
            first = radio.start(recording_key=seed['key'], launch=launch)
        occurrence = first['entries'][0]['occurrenceId']
        assert radio.rotate_recording(first['episode_id'], occurrence)['ok']
        wait_for_preparation(radio)
        next_entry, = radio.recording_transition(first['episode_id'], occurrence, advance=True)['entries']
        before = store.playlists.device_playlist(first['local_id'])

        def cold_planner(*args, **kwargs):
            raise AssertionError('Returning a saved successor must not load the planning model')

        monkeypatch.setattr('yt_playlist.web.radio_session.RadioCandidates', cold_planner)
        reopened = PlaylistRadio(app.state.ctx)
        try:
            with reopened.launch_request('recording-radio-retry') as launch:
                replay = reopened.start(recording_key=seed['key'], launch=launch)
            assert replay['joined'] and replay['episode_id'] == first['episode_id']
            assert replay['entries'][0]['occurrenceId'] == occurrence
            assert reopened.recording_transition(first['episode_id'], occurrence, advance=True)['entries'] == [next_entry]
            # An explicit application slot request for the saved successor
            # must also avoid waiting for the cold planner.
            assert reopened.rotate_recording(first['episode_id'], next_entry['occurrenceId'])['ok']
            assert reopened.session.position == 1
            assert store.playlists.device_playlist(first['local_id']) == before
            # Application shutdown cancels workers without stopping the saved
            # session or replacing its checkpoint with a provider lifecycle.
            def shutdown_workers():
                checkpoint = store.radio_checkpoints.load()
                reopened.stop_workers()
                return checkpoint

            checkpoint = reopened.work.coordinator.call(shutdown_workers)
            assert store.radio_checkpoints.load() == checkpoint
            assert reopened.active
        finally:
            reopened.work.coordinator.call(reopened.stop_workers)
            if reopened.session:
                reopened.session.candidates.close()


@pytest.mark.parametrize('stopped', [False, True], ids=['active', 'stopped'])
def test_restored_recording_radio_finishes_stream_fill_without_native_observer(store, tmp_path, monkeypatch, stopped):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app
    from yt_playlist.web.radio_session import PlaylistRadio

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        seed = radio.seeds()['tracks'][0]
        started = radio.start(recording_key=seed['key'])
        radio.rotate_recording(started['episode_id'], started['entries'][0]['occurrenceId'])
        wait_for_preparation(radio)
        radio.session.directions.filling = True
        if stopped:
            radio.session.request_stop()
        radio._persist(radio.session)
        saved = store.playlists.device_playlist(started['local_id'])
        resumed = PlaylistRadio(app.state.ctx)
        filled = Event()
        publish = resumed.direction_jobs.published

        def observed_fill(session, slot):
            publish(session, slot)
            if not session.directions.pending:
                filled.set()

        def forbidden_observer(*args, **kwargs):
            raise AssertionError('Recording preparation must not request native completion')

        monkeypatch.setattr(resumed.direction_jobs, 'published', observed_fill)
        monkeypatch.setattr(resumed.playback, 'observe', forbidden_observer, raising=False)
        try:
            state = resumed.join()
            assert state['active'] is not stopped
            assert resumed.session.monitoring is not stopped
            resumed.join()  # Repeated rejoin must retain the same maintenance owner.
            if not stopped:
                assert filled.wait(10), {
                    'pending': resumed.session.directions.pending,
                    'filling': resumed.session.directions.filling,
                    'lanes': resumed.direction_jobs._lanes,
                    'runs': resumed.work.executions.records(),
                }
                assert not resumed.session.directions.filling
                assert any(branch['tracks'] for branch in resumed.session.directions.slots if branch)
            else:
                assert not filled.is_set()
            assert resumed.session.position == 0
            assert len(resumed.session.heard) == 1
            assert store.playlists.device_playlist(started['local_id']) == saved
        finally:
            if resumed.session:
                resumed.session.stop.set()
                resumed.session.wake.set()
            assert resumed.work.wait(10)
            resumed.work.coordinator.call(resumed.stop_workers)
            if resumed.session:
                resumed.session.candidates.close()


def test_playlist_radio_keeps_recordings_and_changes_only_unheard_future(store, tmp_path, monkeypatch):
    import pytest
    from fastapi.testclient import TestClient
    from yt_playlist.core.music_api_contract import CreateMusicPlaylist, TrackSelection
    from yt_playlist.composition.music_api_composition import music_api
    from yt_playlist.web.app import create_app

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    store.tracks.upsert_track('cloud-seed', 'Cloud seed', 'Other artist', duration_s=180)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        api = music_api(app.state.ctx)
        rows = store.radio_catalog.starter_library_tracks(600)
        local = [row for row in rows if row.get('local_id')]
        cloud = next(row for row in rows if row['video_id'])
        selections = [TrackSelection(track_id=row['recording_id'], source_id=row['id']) for row in [*local, cloud]]
        source = api.create_playlist(CreateMusicPlaylist(name='Mixed saved order', tracks=selections))
        radio = app.state.ctx.radio
        started = radio.start(playlist_id=source['playlist_id'])
        assert [entry['recordingId'] for entry in started['entries']] == [selection.track_id for selection in selections]
        copied = store.playlists.device_playlist(started['local_id'])
        assert [row['recording_id'] for row in copied['entries']] == [selection.track_id for selection in selections]
        first = copied['entries'][0]
        radio.rotate_recording(started['episode_id'], first['id'])
        assert radio.work.wait(10)
        previous_candidates, previous_directions = radio.session.candidates, radio.session.directions
        with monkeypatch.context() as patch:
            def unavailable(*args, **kwargs):
                raise ValueError('Controlled planning interruption')
            # Apply prepares candidate controls independently; stream output
            # now publishes through separate jobs after that control change.
            patch.setattr(previous_candidates, 'for_tuning', unavailable)
            with pytest.raises(ValueError, match='Controlled planning interruption'):
                radio.tune({'comfort': .75, 'theme': .5, 'energy': .5})
        assert radio.session.candidates is previous_candidates
        assert radio.session.directions is previous_directions
        assert store.playlists.device_playlist(started['local_id']) == copied
        assert radio.tune({'comfort': .75, 'theme': .5, 'energy': .5})['ok']
        wait_for_preparation(radio)
        assert radio.session.directions.energy_start == len(radio.session.heard)
        remaining = store.playlists.device_playlist(started['local_id'])['entries']
        assert (remaining[0]['id'], remaining[0]['recording_id']) == (first['id'], first['recording_id'])
        assert len(remaining) == 3
        assert {row['id'] for row in remaining[1:]}.isdisjoint(row['id'] for row in copied['entries'][1:])
        assert len(store.playlists.device_playlist(source['playlist_id'])['entries']) == 3
        # An energy change starts a new mix balance even for app-owned queues
        # restored with a counting origin from before the current song.
        radio.session.directions.energy_start = 0
        history = list(radio.session.heard)
        current = radio.session.tracks[radio.session.position]
        assert radio.tune({'comfort': .75, 'theme': .5, 'energy': .85})['ok']
        assert radio.session.directions.energy_start == len(history)
        assert radio.session.heard == history
        assert radio.session.tracks[radio.session.position] == current


@pytest.mark.parametrize('choice', ['local-policy', 'local-pin', 'youtube-pin', 'repeated-recording'])
def test_selecting_a_saved_radio_song_preserves_its_occurrence_order_and_source(store, tmp_path, monkeypatch, choice):
    import time
    from fastapi.testclient import TestClient
    from yt_playlist.core.music_api_contract import CreateMusicPlaylist, TrackSelection
    from yt_playlist.composition.music_api_composition import music_api
    from yt_playlist.web.app import create_app

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    for index in range(3):
        store.tracks.upsert_track(f'queued-cloud-{index}', f'Cloud song {index}', 'Cloud artist', duration_s=180)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        api = music_api(app.state.ctx)
        rows = store.radio_catalog.starter_library_tracks(600)
        local = [row for row in rows if row.get('local_id')]
        cloud = [row for row in rows if row.get('video_id')]
        ordered = [cloud[0], cloud[1], local[0], cloud[2], local[1], local[0]]
        source = api.create_playlist(CreateMusicPlaylist(name='Saved radio occurrences', tracks=[
            TrackSelection(track_id=row['recording_id'], source_id=row['id']) for row in ordered]))
        radio = app.state.ctx.radio
        started = radio.start(playlist_id=source['playlist_id'])
        assert radio.work.wait(10)
        initial = radio.recordings.entries(radio.session)
        assert radio.rotate_recording(started['episode_id'], initial[0]['occurrenceId'])['ok']
        following = radio.recording_transition(started['episode_id'], initial[0]['occurrenceId'], advance=True)
        assert following['entries'][0]['occurrenceId'] == initial[1]['occurrenceId']
        assert radio.rotate_recording(started['episode_id'], initial[1]['occurrenceId'])['ok']
        if choice == 'repeated-recording':
            assert radio.rotate_recording(started['episode_id'], initial[2]['occurrenceId'])['ok']
        # Application rotation is immediate; wait for scheduled direction
        # preparation explicitly before trying to choose one of its songs.
        deadline = time.monotonic() + 10
        while radio.session.directions_worker_active and time.monotonic() < deadline:
            time.sleep(.01)
        assert not radio.session.directions_worker_active
        assert radio.work.wait(10)
        monkeypatch.setattr(radio.recordings, 'schedule_directions', lambda _: None)
        target_position = 5 if choice == 'repeated-recording' else 3 if choice == 'youtube-pin' else 2
        target = initial[target_position]
        playlist = store.playlists.device_playlist(started['local_id'])
        assert api.set_playlist_source(started['local_id'], target['occurrenceId'], playlist['content_hash'],
            **({'policy': 'local'} if choice == 'local-policy' else {'pin': ordered[target_position]['id']}))
        before = store.playlists.device_playlist(started['local_id'])
        directions = radio.session.directions
        branch = directions.slots[directions.active]
        branch['tracks'] = [radio.session.tracks[target_position]]
        history = list(radio.session.heard)
        selected = client.post('/radio/select', json={
            'proposal_id': branch['id'], 'menu_id': radio.session.directions.menu_id,
            'recording_key': target['recordingKey'],
        }).json()
        assert selected['ok'] and len(selected['entries']) == 1
        entry = selected['entries'][0]
        assert entry['occurrenceId'] == target['occurrenceId']
        assert entry['sourceId'] == ordered[target_position]['id']
        assert entry['source'] == ('youtube' if choice == 'youtube-pin' else 'local')
        assert store.playlists.device_playlist(started['local_id']) == before
        assert radio.session.heard == history
        # Rotation follows the application's requested occurrence; native
        # output and replies never grant permission to change the saved order.
        for _ in range(2):
            assert radio.rotate_recording(started['episode_id'], entry['occurrenceId'])['ok']
        assert radio.session.position == target_position
        assert [row['key'] for row in radio.session.heard] == [
            *[row['key'] for row in history], target['recordingKey']]
        after = store.playlists.device_playlist(started['local_id'])['entries']
        assert after[:len(before['entries'])] == before['entries']
        assert store.history.listening_window_plays(0, 10**12) == []
