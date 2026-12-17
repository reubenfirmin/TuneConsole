"""Scripts receive shared metadata off the action path, with file-based results."""
import json
import logging
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from yt_playlist.controllers.custom_commands import CustomCommands, OUTPUT_BYTES
from yt_playlist.core.activity import activity_for
from yt_playlist.core.command_contract import PREFIX
from yt_playlist.core.command_log import CommandLog
from yt_playlist.repos.commands import CommandsRepo
from tests.test_music_api import music_api, song
from tests.test_song_actions import seed_song_actions


@pytest.fixture
def commands(store, music_api, tmp_path):
    work = activity_for(SimpleNamespace(store=store))
    worker = CustomCommands(CommandsRepo(store), CommandLog(tmp_path / 'executions.jsonl'),
                            music_api.metadata, CommandsRepo(store).resolve,
                            already_liked=CommandsRepo(store).already_liked,
                            work=work, lock=store._lock)
    store.command_hooks.connect_commands(worker)
    try:
        yield worker
    finally:
        store.command_hooks.disconnect_commands(worker)
        worker.shutdown()
        work.close_admission()
        try:
            assert work.wait(5)
        finally:
            work.coordinator.shutdown()
            assert work.coordinator.join(5)


def definition(kind='manual', *, argv=None, **trigger):
    return {'name': 'My command', 'argv': argv or [sys.executable, '-c',
        'import json,sys; data=json.load(sys.stdin); print(json.dumps(data))'],
        'enabled': True, 'triggers': [] if kind == 'manual' else [{'kind': kind, **trigger}]}


def finished(commands, count):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        records = commands.history.page(size=count + 1)['items']
        if len(records) >= count:
            assert commands.pending.unfinished_tasks == 0 or len(records) == count
            return records
        time.sleep(.01)
    pytest.fail(f'Expected {count} executions; got {records}')


@pytest.mark.parametrize('maintenance', ['catalog_work_evidence', 'spotify_transfer'])
def test_like_and_home_followups_progress_during_maintenance(commands, store, maintenance):
    from yt_playlist.rec.home_prepared import record_visit
    from yt_playlist.web.routes.home_views import after_response

    ids = [song(store, video)[0] for video in ('first', 'second')]
    commands.save(definition('like'))
    ctx = SimpleNamespace(work=commands.work, store=store, logger=logging.getLogger(__name__))
    entered, release = threading.Event(), threading.Event()

    def hold():
        entered.set()
        assert release.wait(15)

    before = store.rec_ledger.card_views('comfort')
    held = commands.work.start_worker(hold, worker=maintenance)
    with ThreadPoolExecutor(1) as pool:
        try:
            assert entered.wait(5)
            home = pool.submit(after_response, ctx, 'visit accounting', record_visit,
                               (store, 100, ('comfort',)))
            for recording in ids:
                commands.emit('like', recording_id=recording)
            rows = finished(commands, 2)
            assert [row['event']['recording_id'] for row in reversed(rows)] == ids
            assert all(row['exit_code'] == 0 for row in rows)
            home.result(3)
            assert store.rec_ledger.card_views('comfort') == before + 1
            assert not held.done()
        finally:
            release.set()
    held.result(5)


def test_only_writer_dispatches_commands_until_application_shutdown(file_backed_store, monkeypatch):
    from yt_playlist.web.app import create_app

    store = file_backed_store
    app = create_app(store, dict, background_work=False)
    worker = app.state.ctx.custom_commands
    observed = []
    monkeypatch.setattr(worker, 'emit', lambda kind, **event: observed.append(kind))
    with TestClient(app, base_url='http://localhost'):
        worker.save(definition('like'))
        assert store.command_hooks.interested('like')
        with store.read_view() as reader:
            assert not reader.command_hooks.interested('like')
            reader.command_hooks.emit('like')
        with store.read_snapshot() as snapshot:
            assert not snapshot.store.command_hooks.interested('like')
            snapshot.store.command_hooks.emit('like')
        store.command_hooks.emit('like')
        assert observed == ['like']
    assert worker.stopping.is_set()
    assert not store.command_hooks.interested('like')
    store.command_hooks.emit('like')
    assert observed == ['like']


def test_file_definitions_and_restart(commands, store):
    before = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    key = commands.save(definition())
    assert key.startswith(PREFIX)
    assert CommandsRepo(store).definitions()[0]['argv'][0] == sys.executable
    assert store.settings.get_setting(key) is None
    replacement = CustomCommands(CommandsRepo(store), commands.history, commands.metadata, commands.resolve,
                                 work=commands.work)
    assert replacement.list() == commands.list()
    commands.delete(key)
    assert not commands.list()
    assert before == {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_interrupted_command_edit_or_delete_keeps_saved_and_running_configuration(commands, store):
    from yt_playlist.core import sqlite as sqlite3

    key = commands.save(definition('like'))
    before = commands.list()
    store.conn.execute("CREATE TEMP TRIGGER interrupt_command_replace BEFORE DELETE ON collection_file_writes "
                       "WHEN OLD.kind='commands' BEGIN SELECT RAISE(ABORT,'Interrupted command replacement'); END")
    try:
        with pytest.raises(sqlite3.IntegrityError, match='Interrupted command replacement'):
            commands.save({**definition('skip'), 'name': 'Replacement'}, key)
        assert commands.list() == before
        assert CommandsRepo(store).definitions() == before
        with pytest.raises(sqlite3.IntegrityError, match='Interrupted command replacement'):
            commands.delete(key)
        assert commands.list() == before
        assert CommandsRepo(store).definitions() == before
    finally:
        store.conn.execute('DROP TRIGGER interrupt_command_replace')


def test_one_command_runs_on_each_selected_event_and_can_still_run_manually(commands, store):
    recording, _ = song(store, 'One')
    config = definition('like')
    config['triggers'] += [{'kind': 'skip'}, {'kind': 'enriched'}]
    key = commands.save(config)
    commands.save({**config, 'enabled': False})
    assert commands.interested('enriched')
    assert not commands.interested('now_playing')
    for kind in ('now_playing', 'like', 'skip', 'enriched'):
        commands.emit(kind, recording_id=recording)
    commands.manual(key, [{'recording_id': recording}])
    commands.pending.join()
    records = commands.history.page()['items']
    assert [record['event']['kind'] for record in records] == ['manual', 'enriched', 'skip', 'like']
    assert {record['command_id'] for record in records} == {key}
    assert all(record['exit_code'] == 0 for record in records)
    replacement = CustomCommands(CommandsRepo(store), commands.history, commands.metadata, commands.resolve,
                                 work=commands.work)
    assert replacement.list() == commands.list()


def test_overlapping_completion_events_run_once(commands, store):
    recording, _ = song(store, 'One')
    commands.already_liked = lambda _recording: True
    config = definition('play_complete')
    config['triggers'].append({'kind': 'play_complete_already_liked'})
    commands.save(config)
    commands.emit('play_complete', recording_id=recording)
    commands.pending.join()
    assert [record['event']['kind'] for record in commands.history.page()['items']] == ['play_complete']


def test_exact_metadata_stdin_one_run_per_selected_track(commands, store):
    a, _ = song(store, 'One')
    b, _ = song(store, 'Two')
    key = commands.save(definition())
    assert commands.manual(key, [{'recording_id': a}, {'recording_id': b}]) == 2
    records = finished(commands, 2)
    payloads = [json.loads(record['stdout']) for record in records]
    assert {p['metadata']['track_id'] for p in payloads} == {a, b}
    assert all(p['contract_version'] == 'tuneconsole.command.v2' for p in payloads)
    assert all('contract_version' not in p['metadata'] for p in payloads)
    for payload, record in zip(payloads, records):
        assert payload['event'] == record['event']
        assert payload['event']['kind'] == 'manual'
        assert payload['metadata']['playlists']
        assert 'groups' in payload['metadata'] and 'genres' in payload['metadata']
        assert record['exit_code'] == 0
    assert payloads[0]['event']['id'] != payloads[1]['event']['id']


def test_invalid_selection_does_not_partially_submit(commands, store):
    a, _ = song(store, 'One')
    key = commands.save(definition())
    with pytest.raises(ValueError, match='no longer exists'):
        commands.manual(key, [{'recording_id': a}, {'recording_id': 999999999}])
    assert commands.future is None
    assert commands.history.page()['items'] == []


def test_preview_and_actual_stdin_are_identical_for_the_same_event(commands, store):
    recording, _ = song(store, 'One')
    from yt_playlist.library.rating_projection import record_observations

    account = store.accounts.upsert_account('main', None, True)
    record_observations(store, account, {'One': 'LIKE'}, source='api', now=100)
    with store.conn as conn:
        conn.execute('INSERT INTO play_events(account_id,recording_id,played_at) VALUES (?,?,?)',
                     (account, recording, 80))
        conn.executemany('''INSERT INTO recording_identifiers(recording_id,scheme,entity_type,value,source,status)
            VALUES (?,'musicbrainz','recording',?,?,'candidate')''',
            [(recording, 'same-mbid', 'musicbrainz'), (recording, 'same-mbid', 'acousticbrainz')])
    key = commands.save(definition())
    event = commands.event('enriched', recording_id=recording, video_id='One',
                           provider='musicbrainz', fields={'genre': None})
    preview = commands.preview(event)
    commands._execute('same-event-run', key, commands.definitions[key], event)
    record = commands.history.page()['items'][0]
    assert record['exit_code'] == 0
    assert json.loads(record['stdout']) == preview
    assert preview['metadata']['identifiers'] == {'scheme': 'musicbrainz', 'values': ['same-mbid']}
    assert preview['metadata']['listening'] == [{'timestamp': 80, 'duration_seconds': None}]
    feedback = preview['metadata']['feedback']
    assert [row['kind'] for row in feedback] == ['like']
    assert preview['event']['fields'] == {'genre': None}
    assert 'local_id' not in preview['event']


def test_exit_code_chain_specific_upstream_and_context(commands, store):
    a, _ = song(store, 'One')
    first = commands.save(definition('like', argv=[sys.executable, '-c', 'raise SystemExit(7)']))
    other = commands.save(definition('manual', argv=[sys.executable, '-c', 'raise SystemExit(7)']))
    downstream_config = definition('command_exit', command_id=first, exit_code=7)
    downstream_config['triggers'].append({'kind': 'enriched'})
    downstream = commands.save(downstream_config)
    commands.save(definition('command_exit', command_id=first, exit_code=0))
    commands.manual(other, [{'recording_id': a}])
    commands.emit('like', recording_id=a)
    records = finished(commands, 3)
    assert [r['command_id'] for r in records] == [downstream, first, other]
    chained = json.loads(records[0]['stdout'])
    assert chained['event']['upstream'] == {'command_id': first, 'run_id': records[1]['id'], 'exit_code': 7}
    assert chained['metadata']['track_id'] == a
    assert chained['event']['original_event']['id'] == records[1]['event']['id']
    with pytest.raises(ValueError, match='cycle'):
        config = definition('command_exit', command_id=downstream, exit_code=0)
        config['triggers'].append({'kind': 'like'})
        commands.save(config, first)
    with pytest.raises(ValueError, match='depend'):
        commands.delete(first)
    commands.emit('enriched', recording_id=a)
    assert finished(commands, 4)[0]['command_id'] == downstream


def test_bounded_output_and_launch_failure(commands, store):
    a, _ = song(store, 'One')
    key = commands.save(definition(argv=[sys.executable, '-c',
        'import sys; sys.stdout.write("x"*1000000); sys.stderr.write("y"*1000000)']))
    commands.manual(key, [{'recording_id': a}])
    record = finished(commands, 1)[0]
    assert record['exit_code'] == 0 and record['output_truncated']
    assert len(record['stdout']) == len(record['stderr']) == OUTPUT_BYTES
    commands.save(definition(argv=['/path/that/does/not/exist']), key)
    commands.manual(key, [{'recording_id': a}])
    record = finished(commands, 2)[0]
    assert record['status'] == 'failed' and record['exit_code'] is None and record['stderr']


def test_cancel_long_script_and_queued_work(commands, store, tmp_path):
    a, _ = song(store, 'One')
    marker = tmp_path / 'started'
    key = commands.save(definition(argv=[sys.executable, '-c',
        'import pathlib,sys,time; pathlib.Path(sys.argv[1]).touch(); time.sleep(120)', str(marker)]))
    commands.manual(key, [{'recording_id': a}, {'recording_id': a}])
    deadline = time.monotonic() + 5
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(.01)
    assert marker.exists()
    future = commands.future
    commands.shutdown()
    future.result(5)
    assert future.done()
    assert all(r['status'] == 'cancelled' for r in finished(commands, 2))


def test_jsonl_pages_and_incomplete_line(tmp_path):
    history = CommandLog(tmp_path / 'log.jsonl')
    history.path.write_bytes(b'incomplete')
    for number in range(45):
        history.append({'id': number, 'stdout': 'é' * 1000})
    assert [r['id'] for r in history.page()['items']] == list(range(44, 24, -1))
    assert history.page()['has_more']
    assert [r['id'] for r in history.page(2)['items']] == [4, 3, 2, 1, 0]
    assert not history.page(2)['has_more']


def test_playlist_edit_once_and_unchanged_publication_is_silent(commands, store):
    a, source = song(store, 'One')
    b, second = song(store, 'Two')
    key = commands.save(definition('playlist_changed'))
    add = commands.save(definition('manual_playlist_add'))
    pid = store.playlists.create_device_playlist('Ordered', [(source, a, 'one')])
    finished(commands, 2)
    saved = store.playlists.device_playlist(pid)
    assert store.playlists.edit_device_playlist(pid, saved['content_hash'], 'append',
        added=[(second, b, 'two')])
    records = finished(commands, 4)
    changed = next(r for r in records if r['command_id'] == key)
    payload = json.loads(changed['stdout'])
    assert payload['metadata'] is None
    assert [e['recording_id'] for e in payload['event']['playlist']['entries']] == [a, b]
    assert [e['recording_id'] for e in payload['event']['changes']['added']] == [b]
    assert next(r for r in records if r['command_id'] == add)['event']['recording_id'] == b
    before = store.command_hooks.playlist_snapshot(pid)
    store.command_hooks.playlist_changed(before, pid)
    commands.pending.join()
    assert len(commands.history.page()['items']) == 4
    store.playlists.set_playlist_tracks(pid, [])
    finished(commands, 5)
    store.playlists.remove_playlist(pid)
    deleted = finished(commands, 6)[0]['event']['playlist']
    assert deleted['id'] == pid and deleted['deleted'] and deleted['entries'] == []
    store.playlists.remove_playlist(pid)
    commands.pending.join()
    assert len(commands.history.page()['items']) == 6


def test_playback_completion_stop_and_skip_are_distinct(commands, store):
    song(store, 'One')
    for kind in ('now_playing', 'play_complete', 'skip', 'playback_ended'):
        commands.save(definition(kind))
    context = dict(video_id='One', at=1., account_id=1, body={})
    store.command_hooks.playback_started(**context)
    store.command_hooks.playback_exit(**context, kind='ended', position=200, duration=200)
    store.command_hooks.playback_exit(**context, kind='bye', position=200, duration=200)
    store.command_hooks.playback_exit(**context, kind='bye', position=200, duration=200)
    assert [r['event']['kind'] for r in reversed(finished(commands, 3))] == ['now_playing', 'play_complete', 'playback_ended']
    store.command_hooks.playback_started(**context)
    store.command_hooks.playback_exit(**context, kind='track_exit', position=20, duration=200)
    assert finished(commands, 5)[0]['event']['kind'] == 'skip'

    # Queue handoff closes the old YouTube document and reports a continuation
    # bye at its final position. This is the outgoing song's completion.
    store.command_hooks.playback_started(**context)
    handoff = {**context, 'body': {'continuation': True}}
    store.command_hooks.playback_exit(**handoff, kind='bye', position=200, duration=200)
    store.command_hooks.playback_exit(**handoff, kind='bye', position=200, duration=200)
    assert [r['event']['kind'] for r in reversed(finished(commands, 8)[:3])] == [
        'now_playing', 'play_complete', 'playback_ended']


def test_already_liked_completion_runs_unless_same_script_ran_for_like_recently(commands, store):
    from yt_playlist.library import rating_projection

    clock = [1_700_000_000.]
    commands.now = lambda: clock[0]
    song(store, 'One')
    song(store, 'Two')
    account = store.accounts.get_accounts()[0].id
    like = commands.save(definition('like'))
    already = commands.save(definition('play_complete_already_liked'))
    context = dict(at=clock[0], account_id=account, body={})

    # A completed unliked song never qualifies.
    store.command_hooks.playback_started(video_id='Two', **context)
    store.command_hooks.playback_exit(video_id='Two', kind='ended', position=200, duration=200, **context)
    assert commands.history.page()['items'] == []

    rating_projection.record_confirmed(store, account, 'One', 'LIKE', clock[0])
    assert finished(commands, 1)[0]['command_id'] == like
    recording = commands.resolve({'video_id': 'One'})
    assert CommandLog(commands.history.path).recent_like_run(
        commands.definitions[already].argv, recording, clock[0] - 86400)
    assert not CommandLog(commands.history.path).recent_like_run(
        [sys.executable, '-c', 'print("different script")'], recording, clock[0] - 86400)
    store.command_hooks.playback_started(video_id='One', **context)
    store.command_hooks.playback_exit(video_id='One', kind='ended', position=200, duration=200, **context)
    commands.pending.join()
    assert len(commands.history.page()['items']) == 1

    # A prior imported like has no Like-triggered run, so this completion runs.
    rating_projection.record_observations(store, account, {'Two': 'LIKE'}, source='sync', now=clock[0])
    store.command_hooks.playback_started(video_id='Two', **context)
    store.command_hooks.playback_exit(video_id='Two', kind='bye', position=200, duration=200,
                                at=context['at'], account_id=account, body={'continuation': True})
    assert finished(commands, 2)[0]['command_id'] == already

    rating_projection.record_confirmed(store, account, 'Two', 'DISLIKE', clock[0])
    store.command_hooks.playback_started(video_id='Two', **context)
    store.command_hooks.playback_exit(video_id='Two', kind='ended', position=200, duration=200, **context)
    commands.pending.join()
    assert len(commands.history.page()['items']) == 2

    # The prior Like run is outside the window; the saved history is still read.
    clock[0] += 86401
    context['at'] = clock[0]
    store.command_hooks.playback_started(video_id='One', **context)
    store.command_hooks.playback_exit(video_id='One', kind='ended', position=200, duration=200, **context)
    assert finished(commands, 3)[0]['event']['kind'] == 'play_complete_already_liked'
    assert CommandLog(commands.history.path).recent_like_run(
        commands.definitions[already].argv, recording, clock[0] - 86400) is False


def test_http_preview_manual_and_settings_persist(store):
    data = seed_song_actions(store)
    with TestClient(data['app'], base_url='http://127.0.0.1') as http:
        commands = data['app'].state.ctx.custom_commands
        config = definition('like')
        config['triggers'].append({'kind': 'enriched'})
        response = http.post('/commands/definitions', json=config)
        assert response.status_code == 200
        key = response.json()['id']
        saved = http.get('/commands/definitions').json()['items'][0]
        assert [trigger['kind'] for trigger in saved['triggers']] == ['like', 'enriched']
        assert '/commands' in http.get('/commands').text
        preview = http.post('/commands/preview', json={'track': {'video_id': 'owned-song'}, 'trigger': 'enriched'})
        assert preview.status_code == 200
        payload = preview.json()
        assert payload['event']['kind'] == 'enriched'
        assert payload['metadata']['title'] == 'Owned Song'
        assert http.get('/commands/history').json()['items'] == []
        response = http.post('/commands/run', json={'command_id': key, 'tracks': [{'video_id': 'owned-song'}]})
        assert response.status_code == 202 and response.json()['queued'] == 1
        assert finished(commands, 1)[0]['exit_code'] == 0


def test_playlist_reorder_removal_and_mixtape_add(commands, store):
    a, source = song(store, 'One')
    b, second = song(store, 'Two')
    changed = commands.save(definition('playlist_changed'))
    add = commands.save(definition('mixtape_add'))
    pid = store.playlists.create_device_playlist('Mix', [
        (source, a, 'one'), (second, b, 'two')], generated=True)
    finished(commands, 3)
    saved = store.playlists.device_playlist(pid)
    entry = saved['entries'][1]
    store.playlists.edit_device_playlist(pid, saved['content_hash'], 'up', occurrence=entry['id'])
    records = finished(commands, 4)
    assert records[0]['command_id'] == changed
    assert records[0]['event']['changes']['reordered']
    assert [e['recording_id'] for e in records[0]['event']['playlist']['entries']] == [b, a]
    saved = store.playlists.device_playlist(pid)
    store.playlists.edit_device_playlist(pid, saved['content_hash'], 'remove', occurrence=entry['id'])
    record = finished(commands, 5)[0]
    assert [e['recording_id'] for e in record['event']['changes']['removed']] == [b]
    assert len([r for r in finished(commands, 5) if r['command_id'] == add]) == 2


def test_ratings_and_enrichment_use_existing_action_paths(commands, store):
    from yt_playlist.library import rating_projection

    recording, source = song(store, 'One')
    for kind in ('like', 'dislike', 'enriched'):
        commands.save(definition(kind))
    account = store.accounts.get_accounts()[0].id
    rating_projection.record_confirmed(store, account, 'One', 'LIKE', 10)
    rating_projection.record_confirmed(store, account, 'One', 'LIKE', 11)
    rating_projection.record_confirmed(store, account, 'One', 'DISLIKE', 12)
    store.enrichment.apply_provider_fields(source, 'musicbrainz', {'genre': 'Dub', 'year': '2001'}, now=13)
    store.enrichment.refresh_genre(recording, {'musicbrainz': ['Dub']}, ['musicbrainz'],
                                   now=14, source_tag='Dub')
    records = list(reversed(finished(commands, 4)))
    assert [r['event']['kind'] for r in records] == ['like', 'dislike', 'enriched', 'enriched']
    assert records[-2]['event']['fields'] == {'mb_year': '2001'}
    assert records[-1]['event']['fields'] == {'genre': 'Dub'}
    assert records[-1]['event']['recording_id'] == recording
    assert any(genre['value'] == 'Dub' for genre in json.loads(records[-1]['stdout'])['metadata']['genres'])


@pytest.fixture
def command_group_inputs(store, monkeypatch):
    from yt_playlist.rec import live_group_seed

    rows = [song(store, f'Song {i}') for i in range(8)]
    for _recording, source in rows:
        store.enrichment.apply_provider_fields(source, 'musicbrainz', {'genre': 'Dub'}, now=19)
    pending = store.prepared_content.pending()
    assert pending
    store.prepared_content.publish_capture(store.prepared_content.capture(pending), 19)

    def plan(evidence, **_kwargs):
        # Supply a grouping decision; exercise actual publication and command delivery.
        assert len(evidence) == len(rows)
        return [({'name': 'Dub', 'display': True}, tuple(row.sound.key for row in evidence))]

    monkeypatch.setattr(live_group_seed, 'plan', plan)
    return rows


def test_group_publication_emits_membership_changes_only(commands, store, command_group_inputs):
    from yt_playlist.rec import group_graph, live_group_worker

    rows = command_group_inputs
    commands.save(definition('grouped'))
    commands.save(definition('regrouped'))
    assert live_group_worker.seed(store, now=20)
    records = finished(commands, len(rows))
    assert {r['event']['recording_id'] for r in records} == {r[0] for r in rows}
    assert all(r['event']['kind'] == 'grouped' and r['event']['groups'] for r in records)
    assert not live_group_worker.seed(store, now=21)
    assert group_graph.prepare_initial(store, now=21)
    assert live_group_worker.groom_batch(store, now=621)
    commands.pending.join()
    assert len(commands.history.page()['items']) == len(rows)


def test_regroup_command_waits_for_successful_membership_commit(commands, store, command_group_inputs, monkeypatch):
    from yt_playlist.rec import group_graph, group_grooming, live_group_worker
    from yt_playlist.repos import live_group_queries

    rows = command_group_inputs
    commands.save(definition('regrouped'))
    assert live_group_worker.seed(store, now=20)
    assert group_graph.prepare_initial(store, now=21)
    recording = rows[0][0]
    original = store.conn.execute('SELECT group_id FROM group_members WHERE recording_id=?', (recording,)).fetchone()[0]
    with store.conn:
        target = live_group_queries.create_group(store.conn, {'name': 'Another group'}, 21)
    monkeypatch.setattr(group_grooming, 'plan_batch', lambda *_args, **_kwargs: (
        [], [(recording, original, target, bytes(32), 1)], {'after': '', 'cycle': 1, 'at': 621}, [], []))
    advance = live_group_queries.advance

    def fail_after_move(*args, **kwargs):
        assert advance(*args, **kwargs)
        raise ValueError('Controlled publication failure')

    with monkeypatch.context() as patch:
        patch.setattr(live_group_queries, 'advance', fail_after_move)
        with pytest.raises(ValueError, match='Controlled publication failure'):
            live_group_worker.groom_batch(store, now=621)
    assert store.conn.execute('SELECT group_id FROM group_members WHERE recording_id=?', (recording,)).fetchone()[0] == original
    assert commands.history.page()['items'] == []
    assert live_group_worker.groom_batch(store, now=621)
    event = finished(commands, 1)[0]['event']
    assert event['kind'] == 'regrouped' and event['recording_id'] == recording
    assert event['previous_groups'] == [original] and event['groups'] == [target]


def test_playback_heartbeat_dedup_and_actual_video(commands, store):
    recording, _ = song(store, 'One')
    commands.save(definition('now_playing'))
    context = dict(video_id='One', at=1., account_id=1,
                   body={'paused': False, 'brandKnown': True, 'outputReady': True})
    store.command_hooks.playback_state(**context)
    store.command_hooks.playback_started(**context)
    store.command_hooks.playback_state(**context)
    record = finished(commands, 1)[0]
    assert record['event']['playback_source'] == {'source': 'youtube', 'video_id': 'One'}
    assert record['event']['recording_id'] == recording
    commands.pending.join()
    assert len(commands.history.page()['items']) == 1


def test_argument_whitespace_is_preserved(commands, store):
    recording, _ = song(store, 'One')
    key = commands.save(definition(argv=[sys.executable, '-c', 'import sys; print(repr(sys.argv[1]))', '  exact  ']))
    commands.manual(key, [{'recording_id': recording}])
    assert finished(commands, 1)[0]['stdout'] == "'  exact  '\n"


def test_live_observation_and_player_exit_invoke_without_history_replay(commands, store):
    from yt_playlist.controllers.playback_observations import admit
    from yt_playlist.composition import playback_feedback
    from yt_playlist.composition.playback_composition import observations

    song(store, 'One')
    for kind in ('now_playing', 'play_complete', 'playback_ended'):
        commands.save(definition(kind))
    body = {'videoId': 'One', 'title': 'One', 'artist': 'Artist', 'brandId': '',
            'brandKnown': True, 'videoVerified': True, 'outputReady': True, 'paused': False}
    live = observations(store)
    live.observe('live', body, 10)
    live.observe('live', body, 11)
    live.observe('player', {**body, 'kind': 'ended', 'position': 200, 'duration': 200}, 210)
    commands.work.start_worker(lambda: playback_feedback.drain(store)).result(5)
    assert store.playback_feedback.pending() == 0
    records = finished(commands, 3)
    assert [r['event']['kind'] for r in reversed(records)] == ['now_playing', 'play_complete', 'playback_ended']
    observation = admit('live', store.accounts.get_accounts(), body, 300)
    assert observation is not None
    # Project saved history without admitting another live playback event.
    row = dict(capture_id='saved-history', kind=observation.kind,
               account_id=observation.account_id, body=observation.body, observed_at=observation.at)
    commands.work.start_worker(lambda: store.playback_feedback.apply_observation(
        row, playback_feedback._prepare, playback_feedback._apply)).result(5)
    assert store.playback_feedback.repository.has_receipt(row['capture_id'])
    assert store.playback_feedback.pending() == 0
    commands.pending.join()
    assert len(commands.history.page()['items']) == 3


def test_local_payload_and_duplicate_delivery(store):
    from uuid import uuid4
    from yt_playlist.library import rating_projection
    from yt_playlist.repos import track_sources

    data = seed_song_actions(store)
    recording = CommandsRepo(store).resolve({'video_id': 'owned-song'})
    local_id = 'local-' + uuid4().hex
    with store.conn:
        track_sources.create(store.conn, recording, None, None, 'Owned Song', 'Artist',
                             local={'local_id': local_id, 'local_root': '/music',
                                    'local_path': '/music/owned.wav',
                                    'local_file': {'revision': [1, 2, 3, 4], 'details': {}}, 'local_present': 1})
    with TestClient(data['app'], base_url='http://127.0.0.1') as http:
        commands = data['app'].state.ctx.custom_commands
        commands.save(definition('now_playing'))
        payload = {'capture': str(uuid4()), 'local_id': local_id, 'kind': 'now_playing'}
        assert http.post('/commands/local-playback', json=payload).status_code == 202
        assert http.post('/commands/local-playback', json=payload).status_code == 202
        record = finished(commands, 1)[0]
        assert record['event']['recording_id'] == recording
        assert record['event']['playback_source'] == {'source': 'local', 'local_id': local_id}
        account = store.accounts.get_accounts()[0].id
        rating_projection.record_confirmed(store, account, 'owned-song', 'LIKE', 100)
        commands.save(definition('play_complete_already_liked'))
        completion = {'capture': str(uuid4()), 'local_id': local_id,
                      'kind': 'play_complete', 'position': 100, 'duration': 100}
        assert http.post('/commands/local-playback', json=completion).status_code == 202
        assert finished(commands, 2)[0]['event']['kind'] == 'play_complete_already_liked'
        preview = http.post('/commands/preview', json={'track': {'recording_id': recording},
            'trigger': 'playlist_changed', 'playlist_id': data['source'],
            'context': {'changes': {'added': [], 'removed': [], 'reordered': True}}}).json()
        assert preview['metadata'] is None and preview['event']['playlist']['entries']
        assert preview['event']['changes']['reordered']
