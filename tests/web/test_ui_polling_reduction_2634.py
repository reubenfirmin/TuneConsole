"""Regression coverage for #2634 UI polling reductions and shared read snapshots."""
import re
import time
import traceback
from types import SimpleNamespace
from fastapi.testclient import TestClient

from yt_playlist.core.bridge import Bridge
from yt_playlist.web.app import create_app


def test_2634_live_ws_delivers_maintenance_and_heartbeat(store, monkeypatch):
    monkeypatch.setenv('YT_PLAYLIST_EXIT_ON_IDLE', '1')
    bridge = Bridge()
    app = create_app(store, lambda: {}, bridge=bridge, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        ctx = app.state.ctx
        with client.websocket_connect('ws://127.0.0.1/live/ws') as ws:
            opening = ws.receive_json()
            assert opening['type'] == 'playback'
            ws.send_json({'type': 'subscribe', 'maintenance': True})
            maint = ws.receive_json()
            assert maint['type'] == 'maintenance'
            assert maint['state']['phase'] == 'idle'
            store.activity_paused = True
            ctx.live_events.notify('maintenance')
            updated = ws.receive_json()
            assert updated['type'] == 'maintenance'
            assert updated['state']['active'] is True
            ws.send_json({'type': 'heartbeat', 'page': 'tab-1'})
            deadline = time.monotonic() + 1.0
            while 'tab-1' not in app.state._ui_presence._pages and time.monotonic() < deadline:
                time.sleep(0.01)
            assert 'tab-1' in app.state._ui_presence._pages


def test_2634_enrich_polling_visibility_and_fresh_idle_stats(store, monkeypatch):
    app = create_app(store, lambda: {}, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        html = client.get('/enrich').text
        assert "document.visibilityState === 'visible'" in html
        assert "data-enrich-active=" in html

        from yt_playlist.web.context import Ctx
        calls = 0
        reports = store.enrichment_reports
        original_snapshot = reports.stats_snapshot

        def counting_snapshot(*args, **kwargs):
            nonlocal calls
            calls += 1
            return original_snapshot(*args, **kwargs)

        monkeypatch.setattr(reports, 'stats_snapshot', counting_snapshot)
        commands = Ctx.enrichment_commands(app.state.ctx)
        before = commands.query()['library_cov']['total']
        store.tracks.upsert_track('fresh', 'Fresh', 'Artist', library=True)
        assert commands.query()['library_cov']['total'] == before + 1
        assert calls == 2


def test_2634_track_history_noop_204_and_shared_read_snapshots(store, monkeypatch):
    entry = store.tracks.upsert_track('v1', 'Track One', 'Artist', 'Album', 180)
    rid = store.tracks.catalog_subject(entry)['recording_id']
    acct = store.accounts.upsert_account('main', None, True)
    pid = store.playlists.upsert_playlist(acct, 'pl-1', 'My Playlist', 1, 'h', 1.0)
    store.playlists.set_playlist_tracks(pid, [entry])

    app = create_app(store, lambda: {}, background_work=False)
    app.state.local_music = type('Local', (), {'catalog': {'tracks': {}, 'copies': {}}, 'local_tracks': lambda self: []})()

    readers = []
    original_acquire = store._acquire_reader

    def tracked_acquire(*args, **kwargs):
        frames = traceback.extract_stack()
        if (any('/web/routes/' in f.filename or 'database_reads.py' in f.filename for f in frames)
                and not any('worker_coordinator.py' in f.filename for f in frames)):
            readers.append(1)
        return original_acquire(*args, **kwargs)

    monkeypatch.setattr(store, '_acquire_reader', tracked_acquire)

    with TestClient(app, base_url='http://127.0.0.1') as client:
        readers.clear()
        page_resp = client.get(f'/track/recording/{rid}')
        assert page_resp.status_code == 200
        # All track page queries share one acquired reader snapshot.
        assert len(readers) == 1
        assert f'hx-get="/track/recording/{rid}/history"' in page_resp.text
        match = re.search(r'data-history-version="([^"]+)"', page_resp.text)
        assert match is not None
        assert "document.visibilityState === 'visible'" in page_resp.text
        version = match.group(1)
        assert f'"X-History-Version": "{version}"' in page_resp.text
        assert client.get(f'/track/recording/{rid}/history?v={version}').status_code == 204
        assert client.get(f'/track/recording/{rid}/history', headers={'X-History-Version': version}).status_code == 204
        assert client.get('/track/v1/history?v=' + version).status_code == 204
        assert client.get('/track/v1/history', headers={'X-History-Version': version}).status_code == 204

        readers.clear()
        pl_resp = client.get(f'/playlist/{pid}')
        assert pl_resp.status_code == 200
        assert len(readers) == 1


def test_2634_taste_local_and_road_trip_guards_and_204(store, monkeypatch):
    app = create_app(store, lambda: {}, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        recall_html = client.get('/taste/recall').text
        assert "document.visibilityState === 'visible'" in recall_html
        match = re.search(r'hx-get="/taste/recall\?v=([^"]*)"', recall_html)
        if match and match.group(1):
            assert client.get(f'/taste/recall?v={match.group(1)}').status_code == 204

        overview_html = client.get('/taste/panels/overview').text
        if 'hx-get="/taste/panels/overview"' in overview_html:
            assert "document.visibilityState === 'visible'" in overview_html

        local_html = client.get('/library/local/tracks').text
        assert "document.visibilityState === 'visible'" in local_html

        from yt_playlist.controllers.road_trip_drafts import RoadTripDrafts

        rt_id = store.road_trip.save_road_trip_recipe(None, 'Trip', 50, ['Artist'], [], 60, 100.0)
        orig_view = RoadTripDrafts.view

        def active_build_view(self, recipe_id=None):
            if recipe_id == rt_id:
                self._jobs.setdefault(rt_id, SimpleNamespace(generation=1))
            return orig_view(self, recipe_id)

        monkeypatch.setattr(RoadTripDrafts, 'view', active_build_view)
        store.road_trip.save_road_trip_draft(rt_id, {
            'recipe_id': rt_id, 'revision': 'rev-1', 'generation': 1,
            'name': 'Trip', 'seed': 1,
            'own_pct': 50, 'familiarity_pct': 50, 'blacklist_genres': [], 'target_minutes': 60,
            'inputs': {'artists': ['Artist'], 'genres': []},
            'pool': [], 'picked': [], 'picks': [], 'banned': [], 'prev': [],
            'targets': {'mine': {}, 'theirs': {}}, 'axes': {'mine': [], 'theirs': []},
            'stats': {'own_count': 0, 'their_count': 0, 'minutes': 0, 'blend_count': 0,
                      'short': {'theirs': 0, 'mine': 0}},
            'building': True, 'phase': 'theirs',
            'pending': [{'kind': 'artist', 'name': 'Artist'}], 'done_inputs': [],
        }, 100.0)
        progress = client.get(f'/road_trip/draft/{rt_id}/progress').text
        assert "document.visibilityState === 'visible'" in progress
        rt_match = re.search(r'/road_trip/draft/\d+/progress\?rev=([^"]+)"', progress)
        assert rt_match is not None
        assert client.get(f'/road_trip/draft/{rt_id}/progress?rev={rt_match.group(1)}').status_code == 204
