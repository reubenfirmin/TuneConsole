"""Independent exact-event and migration audit on a managed private library."""
from collections import Counter
from contextlib import closing
import json
import socket
import sqlite3

import pytest
from fastapi.testclient import TestClient

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


def test_discovery_counts_match_exact_events_and_preserve_exposure_facts(monkeypatch):
    report = {'entry_point': 'ordinary GET /discovery after normal startup migration'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as before:
        before.row_factory = sqlite3.Row
        before.execute('PRAGMA query_only=ON')
        before.execute('BEGIN')
        previous = {row['id']: dict(row) for row in before.execute('''SELECT id,
            discovery_views,discovery_first_shown,discovery_last_shown,discovery_offered_count
            FROM recordings WHERE discovery_entry_id IS NOT NULL''')}
        report['before_schema'] = before.execute('SELECT max(version) FROM schema_changes').fetchone()[0]

    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.24.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        # A play belongs to its exact recording. Each retained event contributes
        # once regardless of the day, generated flag or number of saved sources.
        keys = dict(store.conn.execute('SELECT id,identity_key FROM recordings'))
        events = [dict(row) for row in store.conn.execute('''SELECT id,recording_id,
            unresolved_subject_key,is_generated,day FROM play_events''')]
        counts = Counter(keys.get(event['recording_id'], event['unresolved_subject_key']) for event in events)
        generated = Counter(keys.get(event['recording_id'], event['unresolved_subject_key'])
                            for event in events if event['is_generated'])
        app = create_app(store, dict, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            response = client.get('/discovery')
            assert response.status_code == 200
            tracks, albums = response.context['tracks'], response.context['albums']
            assert tracks and albums
            changed, generated_rows = [], []
            for track in tracks:
                recording = track['recording_id']
                old = previous[recording]
                current = store.conn.execute('''SELECT discovery_views,discovery_first_shown,
                    discovery_last_shown,discovery_offered_count FROM recordings WHERE id=?''',
                    (recording,)).fetchone()
                assert current['discovery_views'] == old['discovery_views']
                assert current['discovery_first_shown'] == old['discovery_first_shown']
                assert current['discovery_last_shown'] == old['discovery_last_shown']
                views = json.loads(old['discovery_views'])
                assert track['offered_count'] == len([key for key in views if not key.startswith('play:')])
                assert track['plays'] == counts[track['identity_key']]
                if current['discovery_offered_count'] != old['discovery_offered_count']:
                    changed.append({'recording': recording, 'title': track['title'],
                                    'before': old['discovery_offered_count'], 'after': track['offered_count']})
                if generated[track['identity_key']]:
                    generated_rows.append({'recording': recording, 'title': track['title'],
                                           'plays': track['plays'], 'generated': generated[track['identity_key']]})
            assert generated_rows

            album_evidence = []
            for album in albums:
                album_id = album['album_id']
                tracklist = store.conn.execute('SELECT current_tracklist_id FROM albums WHERE id=?',
                                              (album_id,)).fetchone()[0]
                if tracklist is not None:
                    members = [row[0] for row in store.conn.execute(
                        'SELECT recording_id FROM album_track_occurrences WHERE tracklist_id=?', (tracklist,))]
                else:
                    members = [row[0] for row in store.conn.execute('''SELECT
                        coalesce(i.recording_id,s.recording_id) FROM album_item_observations i
                        LEFT JOIN track_sources s ON s.id=i.entry_id WHERE i.album_id=?''', (album_id,))]
                expected = sum(counts[keys[recording]] for recording in set(members) if recording in keys)
                assert album['plays'] == expected, (album_id, album['title'], album['plays'], expected)
                album_evidence.append({'album': album_id, 'title': album['title'], 'plays': expected,
                                       'positions': len(members), 'distinct_recordings': len(set(members) - {None}),
                                       'published_tracklist': tracklist})

            report.update(after_schema=store.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0],
                          exact_event_count=len(events), track_rows=len(tracks), album_rows=len(albums),
                          migrated_counts=changed, generated_played_rows=generated_rows,
                          album_counts=album_evidence,
                          pictured=[{key: track[key] for key in ('recording_id', 'title', 'plays', 'offered_count',
                                                               'first_shown')} for track in tracks
                                    if track['recording_id'] == 17600],
                          historical_views_and_exposure_dates_preserved=True)
    report_file('discovery-count-independent.json').write_text(json.dumps(report, indent=2) + '\n')


@pytest.mark.browser
def test_discovery_counts_are_readable_through_the_home_tools_entry(page, monkeypatch):
    """Inspect the owner's actual pool, including the pictured count contrast."""
    from playwright.sync_api import expect
    import uvicorn

    from tests.live_server import LiveServer

    evidence = {'entry_point': 'Home > settled Tools menu > Discovery pools',
                'visual_checks': 'Pool overview and exact pictured row at desktop/TV widths'}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.24.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        target = store.conn.execute('SELECT identity_key,title,discovery_views FROM recordings WHERE id=17600').fetchone()
        expected_plays = store.conn.execute('''SELECT count(*) FROM play_events p
            LEFT JOIN recordings r ON r.id=p.recording_id
            WHERE coalesce(r.identity_key,p.unresolved_subject_key)=?''', (target['identity_key'],)).fetchone()[0]
        expected_shown = sum(not key.startswith('play:') for key in json.loads(target['discovery_views']))
        expected_rows = store.conn.execute(
            'SELECT count(*) FROM recordings WHERE discovery_entry_id IS NOT NULL').fetchone()[0]
        assert expected_plays > 0 and expected_shown > 0
        app = create_app(store, dict, background_work=False)
        page.route('https://**', lambda route: route.abort())
        page.route('**/bridge/status', lambda route: route.fulfill(json={'connected': True}))
        page.set_viewport_size({'width': 1440, 'height': 1100})
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            server = uvicorn.Server(uvicorn.Config(app, port=sock.getsockname()[1], log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                base = f'http://127.0.0.1:{sock.getsockname()[1]}'
                page.goto(base + '/?panel=directions#directions')
                evidence['asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
                page.get_by_role('tab', name='Discover', exact=True).click()
                song = page.locator('#discovery-track-grid > [data-discovery-id]').first
                expect(song).to_be_visible()
                key = song.get_attribute('data-discovery-id')
                named = store.conn.execute('''SELECT r.id,r.title,s.video_id FROM recordings r
                    JOIN track_sources s ON s.id=r.discovery_entry_id WHERE r.identity_key=?''',
                    (key,)).fetchone()
                song.scroll_into_view_if_needed()
                song.hover()
                detail = song.locator('a.tile-scrim')
                expect(detail).to_be_visible()
                expect(detail).to_contain_text(named['title'])
                expect(detail).to_have_attribute('href', f'/track/recording/{named["id"]}')
                play = song.get_by_role('link', name='Play ' + named['title'], exact=True)
                art = song.locator('.entity-thumbnail')
                art.hover(position={'x': 20, 'y': 20})
                expect(play).to_be_visible()
                expect(play).to_have_css('opacity', '1')
                play.click(trial=True, position={'x': 20, 'y': 20})
                expect(play).to_have_attribute('href', 'https://music.youtube.com/watch?v=' + named['video_id'])
                # The old selectors in #1969 fail before reaching these current
                # shared controls. Inspect the real failed-art layout as well.
                page.locator('#home-discovery img').evaluate_all(
                    "images => images.forEach(image => image.dispatchEvent(new Event('error')))")
                page.screenshot(path=report_file('discovery-actual-named-song-1440.png'), full_page=True)
                evidence['named_song'] = dict(named)
                evidence['current_controls'] = {'detail': detail.get_attribute('href'),
                                                'play': play.get_attribute('href')}
                evidence['failed_art_layout'] = []
                for width in (1440, 1024):
                    page.set_viewport_size({'width': width, 'height': 1100})
                    song.scroll_into_view_if_needed()
                    art.hover(position={'x': 20, 'y': 20})
                    bounds = page.locator('#home-discovery').evaluate('''root =>
                        [...root.querySelectorAll('.tile-cover')].map(card => {
                            const art = card.querySelector('.tile-image');
                            return {overflow: art.getBoundingClientRect().bottom
                                - card.getBoundingClientRect().bottom};
                        })''')
                    assert all(item['overflow'] <= 1 for item in bounds)
                    expect(play).to_be_visible()
                    expect(play).to_have_css('opacity', '1')
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    page.screenshot(path=report_file(f'discovery-actual-failed-art-{width}.png'))
                    evidence['failed_art_layout'].append({'width': width, 'cards': len(bounds),
                                                         'maximum_overflow': max(item['overflow'] for item in bounds)})
                page.set_viewport_size({'width': 1440, 'height': 1100})
                page.evaluate('window.scrollTo(0, 0)')
                page.get_by_role('button', name='Tools', exact=True).click()
                menu = page.locator('.tools-pop')
                expect(menu).to_have_css('opacity', '1')
                destination = menu.get_by_role('link', name='Discovery pools', exact=True)
                expect(destination).to_be_visible()
                page.screenshot(path=report_file('discovery-pool-tools-entry.png'))
                destination.click()
                expect(page.get_by_role('heading', name='Discovery Pools', exact=True)).to_be_visible()
                table = page.get_by_role('table', name='Discovery tracks')
                rows = table.locator('tbody tr')
                assert rows.count() == expected_rows
                row = table.locator('tr[data-recording-id="17600"]')
                expect(row).to_contain_text(target['title'])
                expect(row.locator('td').nth(7)).to_have_text(str(expected_plays))
                expect(row.locator('td').nth(8)).to_have_text(str(expected_shown))
                evidence.update(recording_id=17600, title=target['title'], plays=expected_plays,
                                shown=expected_shown, row_count=rows.count(), captures=[])
                for width in (1440, 1024, 1920):
                    page.set_viewport_size({'width': width, 'height': 1100})
                    page.evaluate('window.scrollTo(0, 0)')
                    page.screenshot(path=report_file(f'discovery-actual-overview-{width}.png'))
                    row.scroll_into_view_if_needed()
                    row.hover()
                    page.screenshot(path=report_file(f'discovery-actual-counts-{width}.png'))
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    evidence['captures'].append({'width': width, 'pictured_row': row.inner_text()})
    report_file('discovery-counts-rendered.json').write_text(json.dumps(evidence, indent=2) + '\n')
