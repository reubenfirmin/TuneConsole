"""Focused regressions for #2258 (On Air launch/priority) and #2259 (Mix Tape save/priority/assets)."""
import json
import logging
import os
from pathlib import Path
import re
from types import SimpleNamespace

from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from yt_playlist.core.worker_coordinator import BACKGROUND, INTERACTIVE
from yt_playlist.web import app as webapp
from yt_playlist.web.fao_static import STATIC_BUNDLES
from yt_playlist.web.radio_direction_jobs import RadioDirectionJobs


def _add_playable(store, video_id, title, artist='Artist'):
    store.tracks.upsert_track(video_id, title, artist, duration_s=180, available=True)
    recording_id = store.conn.execute(
        'SELECT recording_id FROM track_sources WHERE video_id=?', (video_id,),
    ).fetchone()[0]
    key = store.conn.execute(
        'SELECT identity_key FROM recordings WHERE id=?', (recording_id,),
    ).fetchone()[0]
    return {'recording_id': recording_id, 'video_id': video_id, 'key': key, 'title': title, 'artist': artist}


def test_mix_tape_save_ignores_unrelated_catalog_version_revision_bump(store):
    account = store.accounts.upsert_account('main', None, True)
    first = _add_playable(store, 'mix-1', 'Song One', 'Artist A')
    second = _add_playable(store, 'mix-2', 'Song Two', 'Artist B')
    _add_playable(store, 'other-1', 'Unrelated One', 'Artist C')
    _add_playable(store, 'other-2', 'Unrelated Two', 'Artist C')

    stale_policy = store.tracks.version_policy()
    # Unrelated background version_group acceptance bumps the global counter.
    store.tracks.edit_recording_relationships('other-2', 'link', now=20, kind='version_group', other_video='other-1')
    assert store.tracks.version_policy()['membership_revision'] != stale_policy['membership_revision']

    app = webapp.create_app(store, lambda: {account: FakeClient()}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        response = client.post('/home/generate', headers={'HX-Request': 'true'}, data={
            'mix_card': '1',
            'launch_id': 'launch-stale-rev',
            'name': 'Late Night Mix',
            'tracks': json.dumps([first, second]),
            'recipe': json.dumps({'version_policy': {'membership_revision': stale_policy['membership_revision']}}),
        })
        assert response.status_code == 200
        assert response.headers.get('X-Mix-Playback') == '1'
        assert response.headers.get('X-Mix-Rejected') is None
        payload = response.json()
        assert payload['added'] == 2
        assert payload['playlist_url'].startswith('/playlist/')


def test_mix_tape_save_deduplicates_in_mix_version_conflict_instead_of_rejecting(store):
    account = store.accounts.upsert_account('main', None, True)
    original = _add_playable(store, 'ver-1', 'Watchtower (Studio)', 'Artist A')
    live = _add_playable(store, 'ver-2', 'Watchtower (Live)', 'Artist A')
    third = _add_playable(store, 'ver-3', 'Different Song', 'Artist B')

    stale_policy = store.tracks.version_policy()
    store.tracks.edit_recording_relationships('ver-2', 'link', now=25, kind='version_group', other_video='ver-1')

    app = webapp.create_app(store, lambda: {account: FakeClient()}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        response = client.post('/home/generate', headers={'HX-Request': 'true'}, data={
            'mix_card': '1',
            'launch_id': 'launch-in-mix-conflict',
            'name': 'Deduped Mix',
            'tracks': json.dumps([original, live, third]),
            'recipe': json.dumps({'version_policy': {'membership_revision': stale_policy['membership_revision']}}),
        })
        assert response.status_code == 200
        assert response.headers.get('X-Mix-Playback') == '1'
        payload = response.json()
        assert payload['added'] == 2
        assert [entry['videoId'] for entry in payload['entries']] == ['ver-1', 'ver-3']


def test_mix_tape_save_uses_interactive_priority_and_logs_rejections(store, monkeypatch, caplog):
    account = store.accounts.upsert_account('main', None, True)
    first = _add_playable(store, 'prio-1', 'Priority Song', 'Artist A')
    app = webapp.create_app(store, lambda: {account: FakeClient()}, background_work=False)
    priorities = []
    with TestClient(app, base_url='http://localhost') as client:
        work = app.state.ctx.work
        original_start = work.start_worker

        def recorded_start(*args, **kwargs):
            if (kwargs.get('name') or kwargs.get('worker')) == 'create generated playlist':
                priorities.append(kwargs.get('priority'))
            return original_start(*args, **kwargs)

        monkeypatch.setattr(work, 'start_worker', recorded_start)
        response = client.post('/home/generate', headers={'HX-Request': 'true'}, data={
            'mix_card': '1',
            'launch_id': 'launch-priority',
            'name': 'Priority Mix',
            'tracks': json.dumps([first]),
        })
        assert response.status_code == 200
        assert response.headers.get('X-Mix-Playback') == '1'
        assert priorities == [INTERACTIVE]

        with caplog.at_level(logging.WARNING, logger='yt_playlist.web'):
            rejected = client.post('/home/generate', headers={'HX-Request': 'true'}, data={
                'mix_card': '1',
                'launch_id': 'launch-missing-track',
                'name': 'Missing Mix',
                'tracks': json.dumps([{'recording_id': 999999, 'title': 'Ghost', 'artist': 'Nobody'}]),
            })
        assert rejected.status_code == 200
        assert rejected.headers.get('X-Mix-Rejected') == '1'
        assert any('Mix Tape save rejected' in rec.getMessage() for rec in caplog.records)


def test_on_air_direction_and_queue_refill_jobs_use_background_parallel_priority(store, monkeypatch):
    scheduled = []

    class FakeWork:
        accepting = True
        coordinator = SimpleNamespace(cancel=lambda name: None)

        def schedule(self, name, target, **kwargs):
            scheduled.append((name, kwargs))

    import threading
    lock = threading.RLock()
    listening = SimpleNamespace(lock=lock, direction_requests=lambda s, force=False: [0, 1])
    jobs = RadioDirectionJobs(FakeWork(), listening, current=lambda s: True, published=lambda s, slot: None)
    session = SimpleNamespace(
        stop=threading.Event(),
        directions=SimpleNamespace(active=0, slots=[None, None, None, None], pending={}),
        directions_pending=False,
        directions_worker_active=False,
    )
    jobs.request(session)
    assert len(scheduled) == 2
    by_kind = {name.split('-')[0]: kwargs for name, kwargs in scheduled}
    assert by_kind['radio_preview_refill'].get('priority') == BACKGROUND
    assert by_kind['radio_preview_refill'].get('parallel') is True
    assert by_kind['radio_stream_replacement'].get('priority') == BACKGROUND
    assert by_kind['radio_stream_replacement'].get('parallel') is True

    app = webapp.create_app(store, lambda: {}, background_work=False)
    radio_scheduled = []
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        def schedule(name, target, **kwargs):
            radio_scheduled.append((name, kwargs))
            # Interactive queue composition now admits the slower provider write.
            if name.startswith('playlist queue '):
                target()

        monkeypatch.setattr(radio.work, 'schedule', schedule)
        s = SimpleNamespace(stop=threading.Event(), directions=None, stopped_by_user=False,
                            local_id=1, delivery=None, playback_intent=None, seed_playback_id=None)
        radio.session = s
        radio.queue.schedule_fill(s)
        radio.queue.dispatch(s)
        radio.session = None
    names = {name.replace('-', ' ').split()[1]: kwargs for name, kwargs in radio_scheduled}
    for kind in ('fill', 'publish'):
        assert kind in names
        assert names[kind].get('priority') == BACKGROUND
        assert names[kind].get('parallel') is True
    assert 'queue' in names
    assert names['queue'].get('priority') == INTERACTIVE


def test_shell_version_meta_changes_only_on_shell_script_edits(store, tmp_path, monkeypatch):
    web = Path(webapp.__file__).parent
    (tmp_path / 'templates').symlink_to(web / 'templates', target_is_directory=True)
    static = tmp_path / 'static'
    static.mkdir()
    replacements = {
        'app.js': 'window.shellTest = 1;',
        'home.js': 'window.homeTest = 1;',
        'app-styles.css': 'body { color: red; }',
        'favicon.svg': '<svg xmlns="http://www.w3.org/2000/svg"/>',
    }
    for names, extension, _, _ in STATIC_BUNDLES.values():
        for name in names:
            filename = name + extension
            path = static / filename
            if filename not in replacements and not path.exists():
                path.parent.mkdir(exist_ok=True)
                path.symlink_to(web / 'static' / filename)
    for name, content in replacements.items():
        path = static / name
        path.write_text(content)
        os.utime(path, ns=(0, 0))
    monkeypatch.setattr(webapp, '__file__', str(tmp_path / 'app.py'))
    app = webapp.create_app(store, lambda: {}, now_fn=lambda: 1000, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        first = client.get('/').text
        asset1 = re.search(r'<meta name="app-asset-version" content="([0-9a-f]{12})">', first).group(1)
        shell1 = re.search(r'<meta name="app-shell-version" content="([0-9a-f]{12})">', first).group(1)

        # CSS-only change bumps asset_v without bumping shell_v.
        (static / 'app-styles.css').write_text('body { color: blue; }')
        os.utime(static / 'app-styles.css', ns=(0, 0))
        css_only = client.get('/').text
        asset2 = re.search(r'<meta name="app-asset-version" content="([0-9a-f]{12})">', css_only).group(1)
        shell2 = re.search(r'<meta name="app-shell-version" content="([0-9a-f]{12})">', css_only).group(1)
        assert asset2 != asset1
        assert shell2 == shell1

        # Shell JS edit bumps both asset_v and shell_v.
        (static / 'app.js').write_text('window.shellTest = 2;')
        os.utime(static / 'app.js', ns=(0, 0))
        shell_edit = client.get('/').text
        asset3 = re.search(r'<meta name="app-asset-version" content="([0-9a-f]{12})">', shell_edit).group(1)
        shell3 = re.search(r'<meta name="app-shell-version" content="([0-9a-f]{12})">', shell_edit).group(1)
        assert asset3 != asset2
        assert shell3 != shell2
