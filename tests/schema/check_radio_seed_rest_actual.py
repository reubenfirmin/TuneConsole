"""On Air starter suggestions on a private actual-library snapshot."""
from contextlib import closing
from datetime import datetime, timezone
import json
import socket

import pytest
from playwright.sync_api import expect
import uvicorn

from tests.audio_model_support import enable_models
from tests.home_fixture_support import returning_listener
from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core.store import Store
from yt_playlist.rec.radio_startup import eligible_seeds, starter_tracks
from yt_playlist.web.app import create_app


def test_seed_listening_evidence():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = report['managed_library']['created_at']
        report['now'] = datetime.fromtimestamp(now, timezone.utc).isoformat()
        named = [dict(row) for row in store.conn.execute('''
            SELECT id,identity_key,title,artist FROM recordings
            WHERE redirect_recording_id IS NULL AND (
                lower(title)='motorcycle emptiness' AND lower(artist) LIKE '%manic street preachers%'
                OR title='1987' AND lower(artist) LIKE '%ticon%')
            ORDER BY id
        ''')]
        assert named
        saved = json.loads(store.settings.get_setting('radio_seed_offer') or '{}')
        offered = saved.get('tracks') or saved.get('seeds') or []
        report['saved_offer'] = {'menu_id': saved.get('menu_id'), 'tracks': offered}
        report['eligible_saved'] = eligible_seeds(store, offered, now, automatic=True)
        with store.read_view() as reader:
            fresh, _, _ = starter_tracks(reader, now)
        report['fresh_offer'] = fresh
        report['listening'] = []
        ids = {row['id'] for row in named} | {row['recording_id'] for row in fresh}
        for recording in sorted(ids):
            detail = store.tracks.recording_detail(recording)
            has_source = detail is not None
            if detail is None:
                detail = next(row for row in named if row['id'] == recording)
            ledger, _ = store.tracks.track_play_ledger(recording)
            report['listening'].append({
                'recording_id': recording, 'title': detail['title'], 'artist': detail['artist'],
                'has_source': has_source,
                'key': detail['identity_key'], 'named': recording in {row['id'] for row in named},
                'ledger': ledger,
                'exact_7d': sum(row['kind'] == 'play' and now - 7 * 86400 <= row['played_at'] <= now
                                for row in ledger),
                'exact_30d': sum(row['kind'] == 'play' and now - 30 * 86400 <= row['played_at'] <= now
                                 for row in ledger),
            })
        report_file('seed-listening-evidence.json').write_text(json.dumps(report, indent=2, default=str))


@pytest.mark.browser
def test_actual_starter_grid_rests_named_replays_and_rechecks_saved_cards(page, monkeypatch):
    report = {'states': []}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    enable_models(monkeypatch)
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = report['managed_library']['created_at']
        # Open a fresh automatic offer on the private snapshot without changing
        # the installed player's session or the owner's saved history.
        with store.conn.atomic():
            store.conn.execute('UPDATE radio_sessions SET selected=0 WHERE selected=1')
        store.settings.set_setting('radio_seed_offer', '')
        named = {'@musicbrainz-recording:f6462a59-2fd0-4f29-80ee-9ddde9d9ed88', '1987|ticon'}
        named_tracks = store.rec_eligibility.offered_recordings(named)
        assert named <= named_tracks.keys()
        account = store.accounts.upsert_account('1953 rendered check', None, False)
        # Keep the named replay cases inside the captured baseline's current
        # seven-day window rather than relying on the date of an older run.
        named_listens = [(key, named_tracks[key].get('video_id'), at)
                         for key in named for at in (now - 7200, now - 1800)]
        store.history.import_listening_events(account, named_listens, source_timezone='UTC')
        report['controlled_named_listens'] = named_listens
        # This checks the returning listener's On air screen. The captured
        # library predates the current persisted onboarding progress.
        returning_listener(store, 'radio', 'mixes', now=now)
        app = create_app(store, dict, now_fn=lambda: now, background_work=False)

        def capture(name):
            songs = page.evaluate('''() => {
                const radio = Alpine.$data(document.querySelector('.radio-home'));
                return {menu_id: radio.seedMenu, tracks: JSON.parse(JSON.stringify(radio.visibleSeeds))};
            }''')
            report['states'].append({'name': name, **songs})
            page.screenshot(path=report_file(name + '.png'), full_page=True)
            report_file('seed-rest-browser.json').write_text(json.dumps(report, indent=2, default=str))
            return songs

        def open_grid():
            tab = page.get_by_role('tab', name='On air', exact=True)
            expect(tab).to_be_visible(timeout=90000)
            if tab.get_attribute('aria-selected') != 'true':
                tab.click()
            expect(page.locator('.radio-seed-start').first).to_be_visible(timeout=90000)

        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1600, 'height': 1100})
                response = page.goto(f'http://127.0.0.1:{port}/', timeout=90000)
                report['entry'] = {'status': response.status,
                                   'read_pending': response.headers.get('x-read-pending')}
                assert response.ok or (response.status == 503 and response.headers.get('x-read-pending') == 'true')
                open_grid()
                report['asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
                first = capture('seed-rest-fresh-desktop')
                assert app.state.ctx.work.wait(30), 'Starter save did not drain'
                issued = json.loads(store.settings.get_setting('radio_seed_offer'))
                assert issued['menu_id'] == first['menu_id']
                assert [track['key'] for track in issued['tracks']] == [track['key'] for track in first['tracks']]
                assert len(first['tracks']) == 16
                keys = {track['key'] for track in first['tracks']}
                report['named_recent_listens'] = store.radio_catalog.seed_listening_counts(named, now, days=7)
                assert all(report['named_recent_listens'][key] >= 2 for key in named)
                assert not keys & named
                counts = store.radio_catalog.seed_listening_counts(keys, now, days=7)
                assert all(counts.get(key, 0) < 2 for key in keys)
                assert len({track['artist'].casefold() for track in first['tracks']}) == 16

                selected = first['tracks'][0]
                report['controlled_listening'] = {'key': selected['key'],
                    'previous_recent_listens': counts.get(selected['key'], 0),
                    'played_at': [now - 7200, now - 1800]}
                store.history.import_listening_events(account, [
                    (selected['key'], selected.get('video_id'), at)
                    for at in report['controlled_listening']['played_at']], source_timezone='UTC')
                response = page.reload(timeout=90000)
                assert response.ok or (response.status == 503 and response.headers.get('x-read-pending') == 'true')
                open_grid()
                page.set_viewport_size({'width': 1920, 'height': 1080})
                refreshed = capture('seed-rest-saved-after-listening-tv')
                assert refreshed['menu_id'] == first['menu_id']
                remaining = [track for track in first['tracks'] if track['key'] != selected['key']]
                assert [track['key'] for track in refreshed['tracks']] == [track['key'] for track in remaining]
                assert [track.get('video_id') for track in refreshed['tracks']] == [
                    track.get('video_id') for track in remaining]
                assert json.loads(store.settings.get_setting('radio_seed_offer')) == issued
