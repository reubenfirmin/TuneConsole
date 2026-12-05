"""Independent real-catalog regeneration and persistence check for #2006."""

from collections import Counter
from contextlib import closing
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import platform
import re
import socket
import time
from urllib.parse import parse_qs, urlsplit

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.conftest import FakeClient, _track
from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.rec import artist_variety, group_learning, rec_params
from yt_playlist.repos import live_group_queries
from yt_playlist.web.app import create_app


def _settle(page):
    page.evaluate('''async () => {
        await document.fonts.ready;
        await Promise.all(document.getAnimations().filter(animation =>
            Number.isFinite(animation.effect.getComputedTiming().endTime)
        ).map(animation => animation.finished.catch(() => {})));
        await new Promise(requestAnimationFrame);
    }''')


@pytest.mark.browser
@pytest.mark.parametrize('vibe', [None, 'energize'], ids=['ordinary', 'energize'])
def test_actual_underworld_regeneration_saves_related_variety(page, monkeypatch, vibe):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    now = datetime.fromisoformat('2026-12-04T11:30:18.602495+00:00').timestamp()
    report = {'entry': 'Home > Mix tapes > Wheelhouse Regenerate > preview > Play mix',
              'python': platform.python_version(), 'chromium': page.context.browser.version,
              'selected_vibe': vibe,
              'controlled': ['historical clock', 'reported anchor allocation',
                             'in-memory provider', 'confirmed playback transport',
                             'remote artwork unavailable'], 'errors': []}
    page.on('pageerror', lambda error: report['errors'].append(str(error)))
    page.route('https://**', lambda route: route.abort())
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        store.conn.execute('UPDATE radio_sessions SET selected=0 WHERE selected=1')
        store.conn.commit()
        target, = store.conn.execute('''
            SELECT g.external_key FROM taste_groups g JOIN group_members m ON m.group_id=g.id
            JOIN recordings r ON r.id=m.recording_id
            WHERE r.title='Confusion The Waitress' AND r.effective_artist='Underworld' LIMIT 1
        ''').fetchone()
        original_allocation = group_learning.mix_allocation

        def reported_anchor(*args, **kwargs):
            allocation = original_allocation(*args, **kwargs)
            assert target in allocation
            return {key: float(key == target) for key in allocation}

        monkeypatch.setattr(group_learning, 'mix_allocation', reported_anchor)
        account = store.accounts.get_master_account().id
        provider = FakeClient()
        app = create_app(store, lambda: {account: provider}, now_fn=lambda: now,
                         background_work=False)
        bridge = app.state.ctx.bridge
        bridge._send = lambda _frame: None
        report['playback_frames'] = []

        def confirm(frame, *, intent=None):
            report['playback_frames'].append(frame)
            query = parse_qs(urlsplit(frame['url']).query)
            bridge.now_playing = {'video_id': query['v'][0],
                'playlist_ytm_id': query['list'][0], 'playback_id': frame.get('playbackId'),
                'paused': False, 'output_ready': True, 'muted': False, 'tab_muted': False,
                'brand_known': True, 'brand_id': ''}
            bridge.now_playing_seen_at = time.monotonic()
            return True

        monkeypatch.setattr(bridge, 'send_control', confirm)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            base = f'http://127.0.0.1:{port}'
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                assert page.goto(base + '/playlists', timeout=90000).ok
                with page.expect_response(base + '/', timeout=90000) as opened_home:
                    page.get_by_role('link', name='Home', exact=True).click()
                report['home_status'] = opened_home.value.status
                report_file('neighbor-review.json').write_text(json.dumps(report, indent=2, default=str))
                assert opened_home.value.ok, report['home_status']
                tab = page.get_by_role('tab', name='Mix tapes', exact=True)
                expect(tab).to_be_visible(timeout=30000)
                tab.click()
                card = page.locator('#gen-wheelhouse')
                expect(card).to_be_visible(timeout=60000)
                if vibe:
                    page.get_by_role('button', name='Tune these mixes', exact=True).click()
                    dialog = page.get_by_role('dialog', name='Tune these mixes', exact=True)
                    expect(dialog.get_by_role('tab', name='Vibe', exact=True)).to_have_attribute(
                        'aria-selected', 'true')
                    with page.expect_response('**/home/vibe', timeout=90000) as chosen_vibe:
                        dialog.get_by_role('radio', name='Energize', exact=True).check()
                    report['vibe_status'] = chosen_vibe.value.status
                    assert chosen_vibe.value.ok
                    expect(page.locator('#home-mode-cards')).to_have_attribute('data-vibe', vibe)
                    assert store.settings.get_setting('home_mix_vibe') == vibe
                    report['entry'] = ('Playlists > Home > Mix tapes > Tune these mixes > '
                                       'Energize > Wheelhouse Regenerate > preview > Play mix')
                _settle(page)
                page.screenshot(path=report_file('neighbor-review-home.png'), full_page=True)
                body = card.locator('[data-tracks]')
                report['before'] = body.evaluate('node => JSON.parse(node.dataset.tracks)')
                with page.expect_response('**/home/refresh-cards', timeout=90000) as refreshed:
                    card.get_by_role('button', name='Regenerate this mix', exact=True).click()
                assert refreshed.value.status == 200
                expected_payload = page.evaluate('''html => new DOMParser()
                    .parseFromString(html, 'text/html')
                    .querySelector('#gen-body-wheelhouse').dataset.tracks''', refreshed.value.text())
                expect(body).to_have_attribute('data-tracks', expected_payload, timeout=15000)
                expect(card).not_to_have_class(re.compile(r'.*\bis-regenerating\b.*'), timeout=15000)
                _settle(page)
                tracks = body.evaluate('node => JSON.parse(node.dataset.tracks)')
                report['offered'] = tracks
                report_file('neighbor-review.json').write_text(json.dumps(report, indent=2, default=str))
                credited = store.artists.credited_rows(tracks)
                counts = Counter(performer for row in credited for performer in artist_variety.members(row))
                report['performers'] = dict(counts)
                cap = int(rec_params.get_param(store, 'modes_artist_cap'))
                assert len(tracks) == 12 and len({row['recording_id'] for row in tracks}) == 12
                assert max(counts.values()) <= cap
                assert len(counts) > 1
                # Independently walk only existing connections, bounded by the
                # implementation's retained neighborhood; no helper result is
                # substituted for the actual served selections.
                definitions = {row['id']: row for row in live_group_queries.definitions(store.conn)}
                adjacency = live_group_queries.adjacency_map(store.conn)
                anchor = next(key for key, row in definitions.items() if row['group_id'] == target)
                reachable, frontier = {anchor}, {anchor}
                for _ in range(3):
                    frontier = {other for key in frontier for other, _likeness, _support
                                in adjacency.get(key, ())} - reachable
                    reachable.update(frontier)
                allowed = {definitions[key]['group_id'] for key in reachable}
                memberships = live_group_queries.member_keys(store.conn)
                report['selected_groups'] = {row['key']: memberships[row['key']] for row in tracks}
                report['anchor'] = target
                assert all(memberships[row['key']] in allowed for row in tracks)
                assert any(memberships[row['key']] != target for row in tracks)
                if vibe:
                    report['vibe_match_boundary'] = store.vibe_predictions.match_boundary(vibe)
                    report['vibe_fit_evidence'] = store.vibe_predictions.ranking_fits(
                        [row['key'] for row in tracks], vibe)
                    report['served_vibe_affinities'] = {row['key']: row.get('serving_context', {}).get(
                        'vibe_affinity') for row in tracks}
                card.locator('.gen-theme').click()
                expect(card.locator('.gen-focus')).to_be_visible()
                expect(card.locator('.gen-title')).to_have_text([row['title'] for row in tracks])
                expect(card.locator('.gen-artist')).to_have_text([row['artist'] for row in tracks])
                for width, height in ((1440, 1000), (1920, 1080)):
                    page.set_viewport_size({'width': width, 'height': height})
                    _settle(page)
                    page.screenshot(path=report_file(f'neighbor-review-preview-{width}.png'), full_page=True)
                selected = [row['video_id'] for row in tracks]
                assert all(selected)
                for row in tracks:
                    provider._catalog[row['video_id']] = _track(row['video_id'], row['title'],
                        row['artist'], album=row.get('album') or '', set_video_id='set-' + row['video_id'])
                with page.expect_response('**/home/generate', timeout=90000) as generated:
                    card.get_by_role('button', name='Save and play this mix', exact=True).click()
                assert generated.value.status == 200
                result = generated.value.json()
                page.wait_for_url(base + result['playlist_url'], timeout=30000)
                remote = provider.created[0][0]
                playlist = store.playlists.get_playlist_for_account(account, remote)
                saved = store.playlists.get_playlist_tracks_with_meta(playlist.id)
                report['saved_playlist_id'] = playlist.id
                report['saved_order'] = [row[1] for row in saved]
                report['provider_order'] = [row['videoId'] for row in provider._tracks[remote]]
                assert report['saved_order'] == selected == report['provider_order']
                expect(page.locator('#playlist-track-body > tr')).to_have_count(12)
                report['saved_labels'] = page.locator('#playlist-track-body').inner_text()
                _settle(page)
                page.screenshot(path=report_file('neighbor-review-saved-playlist.png'), full_page=True)
                report['asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
                report['source_sha256'] = {name: sha256(Path(name).read_bytes()).hexdigest()
                    for name in ('src/yt_playlist/rec/group_home.py', 'src/yt_playlist/rec/group_fallback.py',
                                 'src/yt_playlist/rec/stored_groups.py')}
                report_file('neighbor-review.json').write_text(json.dumps(report, indent=2, default=str))
                assert not report['errors']
