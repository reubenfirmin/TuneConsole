"""Check generated playlist retention on a private library snapshot."""
import json
from contextlib import closing
from time import perf_counter
from uuid import uuid4
from types import SimpleNamespace

import pytest

from tests.conftest import FakeClient, _track
from tests.library_image.fixtures import managed_database, report_file
from tests.test_local_source_storage import snapshot
from yt_playlist.core import playback_feedback
from yt_playlist.core.store import Store
from yt_playlist.library import playlist_gc_retry, playlist_undo, player_events
from yt_playlist.library.playlist_generated import gc_generated_playlists
from yt_playlist.rec import rec_params
from yt_playlist.repos.history import HistoryRepo
from yt_playlist.web.context import Ctx

DAY = 86400


def test_actual_generated_playlist_cleanup(tmp_path):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')

    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        pending = store.playback_feedback.pending()
        report['pending_observations_before_cleanup'] = pending
        report['projected_observations_before_cleanup'] = playback_feedback.drain(store, limit=pending)
        assert store.playback_feedback.next_observation() is None
        now = report['managed_library']['created_at']
        days = rec_params.get_param(store, 'generated_gc_days')
        cutoff = now - days * DAY
        generated = store.playlists.get_quarantined_playlists()
        last_played = store.charts.get_playlist_playback_stats()
        expected_scopes = {pl.playlist_scope_id for pl in store.playlists.get_playlists()
                           if pl.id in last_played and cutoff <= last_played[pl.id][0] <= now}
        started = perf_counter()
        recent_scopes = store.charts.recently_played_playlist_scopes(cutoff, now)
        report['window_query_ms'] = round((perf_counter() - started) * 1000, 2)
        generated_scopes = {pl.playlist_scope_id for pl in generated}
        assert recent_scopes & generated_scopes == expected_scopes & generated_scopes

        # Create disposable destinations from the same real playlist contents. Only
        # the existing provider ID has its own listening history.
        recent = next(pl for pl in generated if pl.track_count and pl.provider_playlist_id
                      and pl.playlist_scope_id in recent_scopes)
        account = recent.account_id
        active, idle = 'PLTC-CLEANUP-ACTIVE', 'PLTC-CLEANUP-IDLE'
        tracks = [_track(video, title, artist, dur=duration, set_video_id=str(position))
                  for position, (_, video, title, artist, duration, _) in enumerate(
                      store.playlists.get_playlist_tracks_with_meta(recent.id)) if video]
        assert tracks
        local_ids = {}
        for remote in (recent.provider_playlist_id, active, idle):
            created = recent.created_at if remote == recent.provider_playlist_id else cutoff - DAY
            copy_id = store.playlists.upsert_playlist(
                account, remote, recent.title, len(tracks), recent.content_hash,
                min(recent.first_seen, cutoff - DAY), created_at=created)
            local_ids[remote] = copy_id
            store.playlists.mark_generated_playlist(remote)
            copied = store.playlists.get_playlist(copy_id)
            playlist_gc_retry.begin(store, copied, now - 2 * 3600, None)

        provider = FakeClient(tracks=dict.fromkeys(local_ids, tracks))
        clients = {account: provider}
        protected = {active}
        report['initial_cleanup_targets'] = [
            dict(provider_id=remote, first_seen=playlist.first_seen, created_at=playlist.created_at,
                 scope=playlist.playlist_scope_id,
                 quarantined=store.playlists.is_quarantined_playlist(playlist.playlist_scope_id))
            for remote, pid in local_ids.items()
            for playlist in [store.playlists.get_playlist(pid)]
        ]
        report.update(check_time=now, cutoff=cutoff, pending_observations=store.playback_feedback.pending(),
                      initial_retries=playlist_gc_retry.deadlines(store))
        report_file('generated-playlist-cleanup-diagnosis.json').write_text(json.dumps(report, indent=2) + '\n')
        results = gc_generated_playlists(store, clients, now, retry_only=True,
                                         protected_playlists=lambda: protected)
        assert [result['ytm'] for result in results] == [idle]
        assert provider.deleted == [idle]
        assert store.playlists.get_playlist(local_ids[active]) is not None
        protected.clear()
        results += gc_generated_playlists(store, clients, now, retry_only=True)
        deleted = {active, idle}
        assert {result['ytm'] for result in results} == deleted
        assert set(provider.deleted) == deleted and len(provider.deleted) == 2
        assert store.playlists.get_playlist(recent.id) is not None
        assert store.playlists.get_playlist(local_ids[recent.provider_playlist_id]) is not None
        assert store.playlists.get_playlist(local_ids[active]) is None
        assert store.playlists.get_playlist(local_ids[idle]) is None
        actions = [action for action in store.actions.get_actions() if action.created_at == now]
        assert len(actions) == 2
        playlist_undo.undo_action(store, actions[0].id, clients, now + 1)
        assert provider.created and store.actions.get_action(actions[0].id).status == 'undone'

        # Keep the real saved order and metadata, and add a controlled local
        # source to exercise account-independent listening on the same library.
        original = store.playlists.device_playlist(recent.id)
        fields = ('track_source_id', 'recording_id', 'recording_reference', 'playback_source_policy', 'source_pin_id')
        entries = [tuple(item[field] for field in fields) for item in original['entries']]
        store.tracks.publish_local_music(snapshot(tmp_path), now)
        local = store.conn.execute("SELECT id,recording_id FROM track_sources WHERE local_id='local-file-0'").fetchone()
        entries.append((local['id'], local['recording_id'], str(uuid4()), 'local', local['id']))
        copies = [store.playlists.create_device_playlist(title, entries, generated=True, now=cutoff - DAY)
                  for title in ('Listened local mix', 'Unplayed local mix')]
        listened, unplayed = copies
        assert HistoryRepo(store).record_local_listen('local-file-0', str(uuid4()), entries[-1][2],
            1, True, True, now, 'UTC', playlist_id=listened)
        assert store.charts.get_playlist_playback_stats()[listened] == (now, 1)
        protected = {pl.id for pl in store.playlists.get_playlists()} - set(copies)
        local_results = gc_generated_playlists(store, {}, now, protected_playlists=lambda: protected)
        assert [result['playlist_id'] for result in local_results] == [unplayed]
        assert store.playlists.get_playlist(listened) is not None
        assert store.playlists.get_playlist(unplayed) is None
        local_action = next(action for action in store.actions.get_actions()
                            if json.loads(action.params_json).get('playlist_id') == unplayed
                            and action.kind == 'gc_generated')
        playlist_undo.undo_action(store, local_action.id, {}, now + 1)
        restored = next(pl for pl in store.playlists.get_playlists()
                        if pl.title == 'Unplayed local mix')
        restored_entries = store.playlists.device_playlist(restored.id)['entries']
        assert [tuple(item[field] for field in fields) for item in restored_entries] == entries

        # The same actual-library recordings must retain an app playlist played
        # on YouTube before it has a provider mirror. Use the real command and a
        # controlled attributed native sample, without an active-player guard.
        youtube_entries = [tuple(item[field] for field in fields) for item in original['entries']]
        youtube_copies = [store.playlists.create_device_playlist(title, youtube_entries,
            account_id=owner, generated=True, now=cutoff - DAY)
            for title, owner in (('Heard YouTube account mix', account),
                                 ('Heard YouTube ownerless mix', None), ('Unplayed YouTube mix', account))]
        video = tracks[0]['videoId']
        for pid in youtube_copies[:2]:
            frames = []
            def send(frame, **options):
                frames.append(frame)
                return True
            commands = Ctx.playback_commands(SimpleNamespace(store=store,
                bridge=SimpleNamespace(send_control=send), now_fn=lambda: now))
            started = commands.play(f'https://music.youtube.com/watch?v={video}', None,
                generated=True, playback_id=uuid4().hex, playlist_id=pid)
            assert started['ok']
            assert player_events.handle_player_event(SimpleNamespace(store=store), {
                'type': 'pevent', 'kind': 'state', 'state': 'playing', 'videoId': video,
                'position': 12, 'duration': 300, 'brandKnown': True,
                'brandId': next(a.brand_account_id or '' for a in store.accounts.get_accounts() if a.id == account),
                'playlistContext': frames[0]['playlistContext']}, now)
            playback_feedback.drain(store, limit=store.playback_feedback.pending())
            assert store.charts.get_playlist_playback_stats()[pid] == (now, 1)
        protected = {pl.id for pl in store.playlists.get_playlists()} - set(youtube_copies)
        youtube_results = gc_generated_playlists(store, {}, now, protected_playlists=lambda: protected)
        assert [row['playlist_id'] for row in youtube_results] == youtube_copies[2:]
        assert all(store.playlists.get_playlist(pid) is not None for pid in youtube_copies[:2])
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()

    kept = len(generated_scopes & recent_scopes)
    report.update(window_days=days, generated_playlists=len(generated_scopes),
                  kept_with_own_playback=kept, outside_window_or_unplayed=len(generated_scopes) - kept,
                  controlled_deletions=len(deleted), active_target_spared=True, controlled_undo=True)
    report.update(local_playback_attributed=True, local_unplayed_collected=True,
                  local_recovery_preserved_occurrences=len(entries))
    report.update(mirrorless_youtube_playback_attributed=True, mirrorless_youtube_unplayed_collected=True)
    report_file('generated-playlist-cleanup.json').write_text(json.dumps(report, indent=2) + '\n')
