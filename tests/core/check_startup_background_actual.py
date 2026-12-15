"""Explicit large-library startup check; never collected by pytest.

Supply a managed private library snapshot or a disposable database in /tmp and a JSON report path.
This changes that copy. Real storage, Radio, recommendation and enrichment workers
run; provider clients, enrichment network calls and generated-playlist GC do not.
Uses uvloop, matching the Linux backend and avoiding restricted-runner selector
wakeup limitations in the default asyncio loop.
"""
import asyncio
from collections import Counter
from contextvars import ContextVar
from dataclasses import replace
import faulthandler
import hashlib
from functools import partial
import json
import logging
import os
from pathlib import Path
import re
from yt_playlist.core import sqlite as sqlite3
import sys
import threading
import time
import traceback
from types import SimpleNamespace
from unittest.mock import patch

import httpx


async def radio_launches(client, ctx, store, bridge, report, *, tuning_and_vibes=False):
    """Real launch/controller/provider-write path with controlled remote responses."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tests.conftest import FakeClient, _track
    from tests.test_playlist_mirroring import MirrorClient
    from tests.sync_support import sync_identity
    from yt_playlist.rec import radio_rotation, rec_params, recurring_choice_fit
    from uuid import uuid4
    from yt_playlist.core.music_api_contract import PlayMusic
    from yt_playlist.composition.music_api_composition import music_api

    class Provider(MirrorClient):
        def __init__(self):
            super().__init__()
            self.operations = Counter()

        def add_playlist_items(self, playlistId, videoIds, **kwargs):
            self.operations['add_playlist_items'] += 1
            return super().add_playlist_items(playlistId, videoIds, **kwargs)

        def create_playlist(self, title, description, *, video_ids=None):
            self.operations['create_playlist'] += 1
            return super().create_playlist(title, description, video_ids=video_ids)

        def get_playlist(self, playlistId, limit=100):
            self.operations['get_playlist'] += 1
            return super().get_playlist(playlistId, limit=limit)

    provider, frames, navigated = Provider(), [], []
    account = store.accounts.get_master_account().id
    ctx.client_provider = lambda: {account: provider}

    async def send(frame):
        # This extension transport deliberately sends nothing back. Queue
        # publication and launch preparation must remain useful without it.
        if frame.get('type') == 'navigate':
            frames.append(frame)
            navigated.append(time.monotonic())
        assert 'id' not in frame, frame

    bridge.connect(send, asyncio.get_running_loop())
    # A genuine sync runs on its own controlled account so no fixture can prune
    # the copied user's library by pretending its remote account is empty.
    sync_account = store.accounts.upsert_account('Isolated sync check', None, False)
    sync_client = FakeClient(playlists=[{'playlistId': 'SYNC_CHECK', 'title': 'Sync check', 'count': 2}],
                            tracks={'SYNC_CHECK': [_track('sync-a', 'Sync A', 'Fixture'),
                                                   _track('sync-b', 'Sync B', 'Fixture')]})
    offer = (await client.get('/radio/seeds')).json()
    assert offer['tracks'], offer
    seed = offer['tracks'][0]
    if not tuning_and_vibes:
        assert offer['menu_id'] and len(offer['tracks']) >= 2
        for track in offer['tracks']:
            exposure = await client.post('/home/listening-response', json={
                'opportunity_id': offer['menu_id'], 'option_id': track['video_id'], 'kind': 'visible'})
            assert exposure.status_code == 204
    with store.read_view() as reader:
        playlist = reader.conn.execute('SELECT id FROM playlists WHERE account_id=? AND track_count '
                                      'BETWEEN 2 AND 6 ORDER BY id LIMIT 1', (account,)).fetchone()
    assert playlist, 'actual copy needs a short saved playlist'
    report['radio_launches'] = []
    report['vibe_generations'] = []

    async def select_vibe(preset):
        row = {'preset': preset}
        report['vibe_generations'].append(row)
        started = time.monotonic()
        response = await client.post('/home/vibe', data={'vibe': preset})
        row['response_seconds'] = time.monotonic() - started
        row['status'] = response.status_code
        assert response.status_code == 200, response.text
        assert f'data-vibe="{preset}"' in response.text
        assert response.text.count('data-recipe=') == 4

    async def start_radio(source):
        response = await client.post('/radio/start', json=source)
        return response, time.monotonic()

    sources = [{'video_id': seed['video_id'], 'menu_id': offer['menu_id']},
               {'video_id': seed['video_id']}, {'playlist_id': playlist[0]}]
    for index, source in enumerate(sources):
        bridge.now_playing = None
        bridge.now_playing_seen_at = None
        vibe = None
        if index == 1:
            vibe = asyncio.create_task(select_vibe('relax'))
            await asyncio.sleep(0)
        sync = asyncio.create_task(asyncio.to_thread(sync_identity, store, sync_account, sync_client, now=time.time()))
        vibe_phase = ('returned' if vibe.done() else 'assembling') if vibe else None
        source = {**source, 'launch_id': f'actual-library-{index}'}
        before = time.monotonic()
        provider.operations.clear()
        if source.get('video_id'):
            selected = await client.post('/radio/seed', json={key: value for key, value in source.items()
                                                            if key in ('video_id', 'menu_id')})
            assert selected.status_code == 200 and selected.json()['ok'], selected.text
            entry = selected.json()['entry']
            source.update(recording_key=entry['recordingKey'], seed_playlist_id=entry['playlistId'])
        else:
            entries = await asyncio.to_thread(music_api(ctx).queue,
                                              PlayMusic(kind='playlist', id=source['playlist_id']))
            entry = entries[0]
        assert entry.get('source') == 'youtube', 'This controlled transport requires a YouTube seed'
        playback_id = uuid4().hex
        dispatched = await client.post('/play', json={
            'url': f"https://music.youtube.com/watch?v={entry['videoId']}", 'mixed': True,
            'playbackId': playback_id, 'playlistId': entry.get('playlistId'),
            'occurrenceId': entry.get('occurrenceId')})
        assert dispatched.status_code == 200 and dispatched.json()['ok'], dispatched.text
        source['seed_playback_id'] = playback_id
        pending = asyncio.create_task(start_radio(source))
        probes = []
        while not pending.done():
            for route in ('/static/favicon.svg', '/bridge/status', '/radio/status'):
                at = time.monotonic()
                response = await asyncio.wait_for(client.get(route), 12)
                probes.append({'path': route, 'seconds': time.monotonic() - at, 'status': response.status_code})
                assert response.status_code == 200
            assert time.monotonic() - before < 60, 'Radio launch exceeded 60s'
            await asyncio.sleep(.1)
        response, responded = pending.result()
        if response.status_code!=200:
            report['radio_launch_failure'] = {'source':source,'status':response.status_code,'body':response.text[:2000],
                'seconds':time.monotonic()-before,'probes':probes}
        assert response.status_code==200, (response.status_code,response.text)
        result = response.json()
        assert result.get('ok'), result
        if 'seed_playlist_id' in source:
            assert result['local_id'] == source['seed_playlist_id']
        occurrence = result['entries'][0]['occurrenceId']
        rotated = await client.post('/radio/rotate', json={
            'episode_id': result['episode_id'], 'occurrence_id': occurrence})
        assert rotated.status_code == 200 and rotated.json()['ok'], rotated.text
        state = {}
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            state = (await client.get('/radio/status')).json()
            if (state.get('launch_id') == source['launch_id'] and state['active'] and state['position'] >= 0
                    and len(state['tracks']) >= 3):
                confirmed = time.monotonic()
                break
            await asyncio.sleep(.2)
        else:
            raise AssertionError((source, {key: state.get(key) for key in (
                'launch_id', 'active', 'position', 'error', 'playlist_id')}))
        saved_queue = [row.get('video_id') for row in state['tracks']]
        if 'video_id' in source:
            assert saved_queue[0] == source['video_id']
        launch = {'source': source, 'seconds': confirmed - before,
                  'response_seconds': responded - before,
                  'navigation_seconds': navigated[index] - before, 'playlist': state['playlist_id'],
                  'queue': saved_queue, 'probes': probes, 'vibe_phase_at_start': vibe_phase,
                  'provider_operations': dict(provider.operations)}
        report['radio_launches'].append(launch)
        if not tuning_and_vibes:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                state = (await client.get('/radio/status')).json()
                directions = state['directions']
                if len(directions) == 4 and all(branch['tracks'] and not branch['filling'] for branch in directions):
                    break
                await asyncio.sleep(.1)
            else:
                raise AssertionError(f'Radio did not fill four directions for {source}')
            saved_queue = [row.get('video_id') for row in state['tracks']]
            launch['queue'] = saved_queue
            launch['menu_seconds'] = time.monotonic() - before
            launch['groups'] = [branch['cluster_id'] for branch in directions]
            launch['stream_lengths'] = [len(branch['tracks']) for branch in directions]
            groups = set(launch['groups'])
            local_fallback = groups == {'local'}
            launch['menu_source'] = 'local' if local_fallback else 'prepared'
            if not local_fallback:
                assert 'local' not in groups and None not in groups, launch
            assert all(branch['tracks'] for branch in directions), launch
            # Adjacent routes can share a group. Check the actual first songs.
            heads = [branch['tracks'][0] for branch in directions]
            assert all(radio_rotation.spaced([track], heads[:i]) for i, track in enumerate(heads)), heads
            active = next(branch for branch in directions if branch['active'])
            assert [track['video_id'] for track in active['tracks'][:len(saved_queue) - 1]] == saved_queue[1:]
            assert len(active['tracks']) == 6
            if index == 0:
                menu_id = offer['menu_id']
                ledger = store.rec_ledger.evidence()
                action_id = f"{menu_id}:choice:{seed['video_id']}"
                deadline = time.monotonic() + 150
                while not ledger.get('response', action_id) and time.monotonic() < deadline:
                    await asyncio.sleep(.25)
                choice = ledger.get('response', action_id)
                assert choice is not None, 'The starting song selection did not reach the choice ledger'
                saved = ledger.get('opportunity', menu_id)
                assert saved['recurring']['decision'] == 'radio_seed'
                events = [row for row in ledger.records('response') if row['opportunity_id'] == menu_id]
                observed = recurring_choice_fit.observations([saved], events, ctx.now_fn(),
                    attribution=rec_params.get_param(store, 'choice_attribution_h') * 3600,
                    since=saved['at'])
                assert observed['mix_card'] == observed['radio_switch'] == []
                starting_song, = observed['radio_seed']
                positions = [row['position'] for row in saved['options'] if row['id'] == seed['video_id']]
                assert positions == [starting_song.options[starting_song.selected][0]]
                assert len(starting_song.options) == len(offer['tracks'])
                launch['starting_song_attribution'] = {'choices': 1, 'visible_songs': len(starting_song.options)}
        replay = await client.post('/radio/start', json=source)
        assert replay.status_code == 200 and replay.json().get('playlist_id') == state['playlist_id'], replay.text
        assert provider.operations['create_playlist'] <= 1
        if tuning_and_vibes and index < 2:
            launch['vibe_phase_at_tune'] = ('returned' if vibe.done() else 'assembling') if vibe else None
            before_tune = time.monotonic()
            tune = await client.post('/radio/tune', json={**state['tuning'], 'energy': .23})
            tuned = tune.json()
            launch['chill_seconds'] = time.monotonic() - before_tune
            assert tune.status_code == 200 and tuned['ok'], tuned
            assert tuned['tuning']['energy'] == .23 and tuned['directions'], tuned
            assert tuned['active'] and tuned['playlist_id'] == state['playlist_id']
            assert bridge.now_playing is None
        await asyncio.wait_for(sync, 15)
        if vibe is not None:
            await vibe
            if tuning_and_vibes:
                await select_vibe('energize')
        await client.post('/radio/stop')
    assert len(frames) == len(sources), frames
    if not tuning_and_vibes:
        assert all(launch['seconds'] <= 2.0 for launch in report['radio_launches']), [
            (launch['source'], launch['seconds']) for launch in report['radio_launches']]
    report['radio_navigation_frames'] = frames
    report['controls'] += ' Radio launches use controlled provider CRUD, silent one-way commands and app occurrence rotation; '
    report['controls'] += 'a real sync runs on an additional isolated account. Automatic sync is suppressed.'


def protected_fingerprints(store, *, added_recipe_id=None):
    from yt_playlist.repos.state_document_files import RECIPES

    protected_queries = {
        'paid_requests': 'SELECT * FROM album_description_requests ORDER BY id',
        'saved_recipes': '''SELECT id,recipe_id,recipe_revision,recipe_created_at,recipe_media,recipe_model,recipe_journey,
            recipe_opportunity_id,recipe_option_id,recipe_recovery_filename,recipe_recovery_digest,recipe_recovery_bytes,
            id AS selection_owner FROM playlist_scopes WHERE recipe_revision IS NOT NULL ORDER BY recipe_id''',
        'road_trip_recipes': 'SELECT * FROM road_trip_recipes ORDER BY id',
        'user_choices': 'SELECT * FROM current_runtime_choices ORDER BY id',
    }
    result = {}
    for name, query in protected_queries.items():
        digest, count = hashlib.sha256(), 0
        for row in store.conn.execute(query):
            if name == 'saved_recipes' and added_recipe_id is not None and row['recipe_id'] == added_recipe_id:
                continue
            digest.update(json.dumps(tuple(row), ensure_ascii=False, allow_nan=False).encode())
            if name == 'saved_recipes':
                facets = RECIPES.read(store.conn, f"facets:{row['selection_owner']}")
                digest.update(json.dumps(facets, ensure_ascii=False, allow_nan=False).encode())
            elif name == 'road_trip_recipes':
                selections = RECIPES.read(store.conn, f"road-trip:{row['id']}")
                draft = RECIPES.read(store.conn, f"draft:{row['id']}")
                digest.update(json.dumps([selections, draft], ensure_ascii=False, allow_nan=False).encode())
            digest.update(b'\n')
            count += 1
        result[name] = {'rows': count, 'sha256': digest.hexdigest()}
    return result


async def check(path, report_path, *, launch_radio=False, launch_mix=None, check_ownership=False,
                tuning_and_vibes=False, trace_schema=False, unrelated_radio=False):
    import uvloop
    from tests.library_image.fixtures import managed_database
    cache = Path(__file__).resolve().parents[2] / '.pytest_cache'
    assert (managed_database(path) == path or
            (path.is_relative_to(Path('/tmp')) or path.is_relative_to(cache)) and path.name.startswith('tuneconsole-'))
    os.environ['YT_PLAYLIST_HOME'] = str(path.with_suffix('.home'))
    os.environ.pop('DEEPSEEK_API_KEY', None)
    from yt_playlist.core.bridge import Bridge
    from yt_playlist.core import db_snapshot
    from yt_playlist.composition.store import Store
    from yt_playlist.providers import enrichment
    from yt_playlist.rec import transient
    from yt_playlist.web.app import create_app
    from yt_playlist.web.radio_session import PlaylistRadio

    counts = Counter()
    report = {'snapshot': str(path), 'bytes': path.stat().st_size,
              'python': sys.version, 'sqlite': sqlite3.sqlite_version, 'uvloop': uvloop.__version__,
              'status': 'failed', 'requests': [],
              'controls': 'Real storage, Radio, recommendation and enrichment workers; no live provider clients; '
                          'enrichment waterfall and artwork network calls suppressed; '
                          'provider availability controlled false; generated-playlist GC deferred.'}
    join, configure = PlaylistRadio.join, enrichment.provider_configuration
    joined = threading.Event()
    configured = threading.Event()

    def observed_join(manager, *args, **kwargs):
        counts['radio_join_attempts'] += 1
        result = join(manager, *args, **kwargs)
        if manager.session is not None:
            counts['radio_checkpoint_restored'] += 1
        joined.set()
        return result

    def observed_configuration(*args, **kwargs):
        result = configure(*args, **kwargs)
        counts['enrichment_configuration'] += 1
        configured.set()
        return result

    def save_report():
        report['workers'] = dict(counts)
        report_path.write_text(json.dumps(report, indent=2))

    store = Store(path)
    # Request readers override store.conn and store._lock in their own context.
    # Check ownership of the original shared connection throughout the replay.
    serving_connection, serving_lock = store.conn, store._lock
    fingerprints = partial(protected_fingerprints, store)
    from yt_playlist.core.connection_lock import ConnectionLock
    acquire,release = ConnectionLock.acquire,ConnectionLock.release
    acquired_at,lock_stats = {},{}
    def observed_acquire(lock,*args,**kwargs):
        acquired = acquire(lock,*args,**kwargs)
        if lock is serving_lock and acquired and lock._local.depth == 1:
            acquired_at[threading.get_ident()] = time.monotonic()
        return acquired
    def observed_release(lock):
        started = acquired_at.pop(threading.get_ident(),None) if lock is serving_lock and lock._local.depth == 1 else None
        release(lock)
        if started is not None:
            stats = lock_stats.setdefault(threading.current_thread().name,{'count':0,'max_hold_seconds':0})
            stats['count'] += 1
            stats['max_hold_seconds'] = max(stats['max_hold_seconds'],time.monotonic()-started)
    wait_record = store._lock._diagnostics.record
    def observed_wait(wait,outcome,*,background):
        stats = lock_stats.setdefault('background_wait' if background else 'foreground_wait',{'count':0,'max_wait_seconds':0})
        stats['count'] += 1
        stats['max_wait_seconds'] = max(stats['max_wait_seconds'],wait)
        return wait_record(wait,outcome,background=background)
    ownership_errors = []
    schema_queries = {}
    preparation_schema_queries = {}
    publication_schema_queries = {}
    schema_trace = threading.local()
    launch_trace = ContextVar('radio_launch_trace', default=None)
    report['radio_launch_sql'] = []
    catalog_sql = re.compile(r'\bsqlite_(?:temp_)?(?:schema|master)\b|'
                             r'\b(?:pragma[._ ]+)(?:\w+\.)?(?:table_[x]?info|table_list|index_[x]?info|'
                             r'index_list|foreign_key_list|schema_version|user_version)\b', re.IGNORECASE)
    from yt_playlist.core.db_diagnostics import DiagnosticConnection, DiagnosticCursor
    from yt_playlist.web.radio_session import PlaylistRadio
    call = DiagnosticCursor._call
    finish = DiagnosticConnection._finish
    start = PlaylistRadio.start

    def trace_schema_reads(operation, destination):
        def traced(*args, **kwargs):
            previous = getattr(schema_trace, 'destination', schema_queries)
            schema_trace.destination = destination
            try:
                return operation(*args, **kwargs)
            finally:
                schema_trace.destination = previous
        return traced

    def record_sql(stats, stage, sql, started):
        elapsed = time.perf_counter() - started
        row = stats.setdefault((stage, sql), {'count': 0, 'seconds': 0.0})
        row['count'] += 1
        row['seconds'] += elapsed

    def traced_start(manager, *args, **kwargs):
        stats = {}
        token = launch_trace.set(stats)
        started = time.perf_counter()
        try:
            return start(manager, *args, **kwargs)
        finally:
            launch_trace.reset(token)
            report['radio_launch_sql'].append({
                'elapsed_seconds': time.perf_counter() - started,
                'driver_calls': sum(row['count'] for row in stats.values()),
                'sql_calls': sum(row['count'] for (stage, _), row in stats.items()
                                 if stage in ('execute', 'executemany', 'executescript')),
                'driver_seconds': sum(row['seconds'] for row in stats.values()),
                'commits': stats.get(('transaction', 'COMMIT'), {}).get('count', 0),
                'launch_id': kwargs['launch'].launch_id,
                'playlist_source': kwargs.get('playlist_id'),
                'queries': [dict(stage=stage, sql=' '.join((sql or '').split()), **row)
                            for (stage, sql), row in stats.items()],
            })

    def traced_finish(conn, sql, target, *args):
        stats = launch_trace.get()
        if stats is None or not conn.in_transaction:
            return finish(conn, sql, target, *args)
        started = time.perf_counter()
        try:
            return finish(conn, sql, target, *args)
        finally:
            record_sql(stats, 'transaction', sql, started)

    def owned_call(cursor, stage, target, *args):
        if check_ownership and cursor.connection is serving_connection and not serving_lock.held_by_current_thread:
            error = {'thread': threading.current_thread().name, 'stage': stage,
                     'stack': traceback.format_stack(limit=15)}
            if len(ownership_errors) < 20:
                ownership_errors.append(error)
            # Check before entering SQLite; reproducing a connection-mutex/GIL
            # deadlock would prevent even asyncio's timeout from firing.
            raise AssertionError('Serving connection used without its lock')
        if trace_schema and stage in ('execute', 'executemany', 'executescript') and catalog_sql.search(args[0]):
            sql = args[0]
            queries = getattr(schema_trace, 'destination', schema_queries)
            if sql not in queries:
                queries[sql] = dict(count=0, stack=traceback.format_stack(limit=12))
            queries[sql]['count'] += 1
        stats = launch_trace.get()
        if stats is None:
            return call(cursor, stage, target, *args)
        started = time.perf_counter()
        try:
            return call(cursor, stage, target, *args)
        finally:
            record_sql(stats, stage, cursor._sql, started)
    ownership = patch.object(DiagnosticCursor, '_call', owned_call)
    launched_playlist = None
    try:
        before = time.monotonic()
        if trace_schema:
            trace_schema_reads(store.init_schema, preparation_schema_queries)()
        else:
            store.init_schema()
        report['admission_seconds'] = time.monotonic() - before
        protected_before = fingerprints()
        report['protected_before'] = protected_before
        history = list(map(tuple, store.conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        saved = store.radio_checkpoints.load()
        checkpoint = saved[0] or {}
        queue = [track['video_id'] for track in checkpoint.get('tracks', [])]
        tracks = checkpoint.get('tracks') or checkpoint.get('initial_tracks') or []
        matching = bool(not checkpoint.get('stopped') and tracks and checkpoint.get('app_owned'))
        report['saved_radio_queue_size'] = len(queue)
        report['radio_startup_presence'] = 'saved app episode' if matching else 'no active saved episode'
        if matching:
            report['controls'] += ' The restored episode monitor is held while its saved queue is checked.'
        bridge = Bridge()
        registry = {provider['name']: SimpleNamespace(available=lambda store: False) for provider in enrichment.PROVIDERS}
        start_monitor = PlaylistRadio._start_monitor

        def start_live_monitor(manager, session):
            # The saved queue is compared before the simulated player can advance it.
            if not matching or session.episode_id != checkpoint['episode_id']:
                return start_monitor(manager, session)

        with patch.object(PlaylistRadio, 'join', observed_join), \
             patch.object(db_snapshot, 'schema_version',
                          trace_schema_reads(db_snapshot.schema_version, publication_schema_queries)), \
             patch.object(PlaylistRadio, '_start_monitor', start_live_monitor), \
             patch.object(enrichment, 'provider_configuration', observed_configuration), \
             patch.object(ConnectionLock,'acquire',observed_acquire), \
             patch.object(ConnectionLock,'release',observed_release), \
             patch.object(store._lock._diagnostics,'record',observed_wait), \
             patch('yt_playlist.web.background_jobs.BackgroundJobs._sync'), \
             patch('yt_playlist.composition.updatecheck._raw_version', return_value='0.0.0.dev0'), \
             patch('yt_playlist.enrich.artwork.retry_due', return_value=0):
            app = create_app(store, lambda: {}, bridge=bridge, background_work=True)
            ctx = app.state.ctx
            ctx.rec_worker.gc_initial_s = 3600
            ctx.enrich_worker.waterfall_fn = partial(lambda *args, **kwargs: [], registry=registry)
            ctx.enrich_worker.idle_sleep_s = .2

            async def send(frame):
                assert 'id' not in frame, frame

            bridge.connect(send, asyncio.get_running_loop())
            bridge.now_playing = {'video_id': 'isolated-current-video', 'title': 'Controlled presence',
                                  'playlist_ytm_id': 'isolated-ordinary-playlist', 'paused': False}
            if matching and not unrelated_radio:
                position = checkpoint.get('position', -1)
                track = tracks[position] if 0 <= position < len(tracks) else tracks[0]
                bridge.now_playing.update(video_id=track['video_id'], playlist_ytm_id=checkpoint['playlist'])
            bridge.now_playing_seen_at = time.monotonic()
            ownership.start()
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost') as client:
                    for _ in range(3):
                        for route in ('/static/favicon.svg', '/bridge/status', '/radio/status', '/home/onboard/status', '/'):
                            before = time.monotonic()
                            worker_reads = counts['enrichment_configuration']
                            response = await asyncio.wait_for(client.get(route), 12)
                            report['requests'].append({'path': route, 'status': response.status_code,
                                'seconds': time.monotonic() - before,
                                'enrichment_reads_before': worker_reads,
                                'enrichment_reads_after': counts['enrichment_configuration']})
                            save_report()
                            assert response.status_code == 200, (route, response.status_code)
                            if route == '/radio/status':
                                state = response.json()
                                assert [track['video_id'] for track in state['tracks']] == queue
                                assert state['active'] == matching
                        await asyncio.to_thread(transient.radio_list_ids, store)
                        await asyncio.sleep(.1)
                    # Status can project the saved queue before warm-up finishes.
                    assert await asyncio.to_thread(joined.wait, 12), counts
                    if matching:
                        assert counts['radio_checkpoint_restored'], counts
                        assert ctx.radio.session.episode_id == checkpoint['episode_id']
                    else:
                        assert counts['radio_join_attempts'] and not counts['radio_checkpoint_restored'], counts
                        assert ctx.radio.session is None
                    if launch_mix is not None:
                        launched_playlist = await launch_mix(client, ctx, store, bridge, report)
                        assert launched_playlist
                        save_report()
                    if launch_radio:
                        with store._lock:
                            assert fingerprints()==protected_before
                            assert store.radio_checkpoints.load() == saved
                        report['protected_before_controlled_radio_exact'] = True
                        with patch.object(PlaylistRadio, 'start', traced_start), \
                             patch.object(DiagnosticConnection, '_finish', traced_finish):
                            await radio_launches(client, ctx, store, bridge, report,
                                                 tuning_and_vibes=tuning_and_vibes)
                    # Shutdown cancels pending turns. Let enrichment run after the timed launches.
                    assert await asyncio.to_thread(configured.wait, 60), counts
            assert not ownership_errors, ownership_errors
            # A snapshot publication checks the header version without scanning the catalog.
            assert publication_schema_queries.keys() <= {'PRAGMA main.schema_version'}
            assert not schema_queries, {sql: detail['count'] for sql, detail in schema_queries.items()}
            with store._lock:
                assert list(map(tuple, store.conn.execute('SELECT * FROM schema_changes ORDER BY version'))) == history
                saved_radio_exact = store.radio_checkpoints.load() == saved
                if not launch_radio or store.activity_paused:
                    assert saved_radio_exact
                added_recipe_id = None
                if launched_playlist is not None:
                    recipes = store.conn.execute(
                        'SELECT recipe_id AS id FROM playlist_scopes '
                        'WHERE provider_playlist_id=? AND recipe_revision IS NOT NULL', (launched_playlist,)).fetchall()
                    assert len(recipes) == 1, (launched_playlist, recipes)
                    added_recipe_id = recipes[0]['id']
                    report['expected_added_mix_recipe'] = {'playlist': launched_playlist, 'id': added_recipe_id}
                assert fingerprints(added_recipe_id=added_recipe_id) == protected_before
                report['protected_sources_and_paid_files_exact'] = True
                report['regular_history'] = list(map(tuple,store.conn.execute('SELECT version,name FROM schema_changes ORDER BY version')))
            report['historical_version'] = history[-1][0]
            report['history_exact'] = True
            report['saved_radio_exact'] = saved_radio_exact
            report['status'] = 'passed'
    except BaseException as exc:
        report['error'] = repr(exc)
        raise
    finally:
        ownership.stop()
        report['connection_ownership_errors'] = ownership_errors
        if trace_schema:
            report['startup_preparation_schema_queries'] = preparation_schema_queries
            report['snapshot_publication_schema_queries'] = publication_schema_queries
            report['runtime_schema_queries'] = schema_queries
        report['serving_lock'] = lock_stats
        save_report()
        if 'ctx' in locals() and ctx.radio.session is not None:
            ctx.radio.session.candidates.close()
        store.conn.close()


if __name__ == '__main__':
    import uvloop
    logging.basicConfig(level=logging.INFO)
    asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
    faulthandler.dump_traceback_later(90, exit=True)
    try:
        uvloop.run(check(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(),
                        launch_radio='--radio' in sys.argv[3:],
                        check_ownership='--check-ownership' in sys.argv[3:],
                        unrelated_radio='--unrelated-radio' in sys.argv[3:]))
    finally:
        faulthandler.cancel_dump_traceback_later()
