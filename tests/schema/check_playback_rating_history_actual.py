"""Inspect retained rating-at-start evidence in a managed library snapshot."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import json
import hashlib
from pathlib import Path
import socket
import time

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core.playback_inbox_file import inbox_path, read
from yt_playlist.core.store import Store
from yt_playlist.core import updatecheck
from yt_playlist.rec import listening_analytics
from yt_playlist.rec.listening_dates import day
from yt_playlist.web.app import create_app


def test_retained_start_rating_evidence():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.conn.execute('PRAGMA query_only=ON')
        month = lambda at: datetime.fromtimestamp(at, timezone.utc).strftime('%Y-%m')
        monthly = defaultdict(Counter)
        starts, plays = {}, []
        kinds, first_kind, rate_shapes = Counter(), {}, Counter()
        rating_fields = Counter()
        for row in store.conn.execute('SELECT account_id,kind,video_id,playlist_ytm_id,at,payload '
                                      'FROM player_events ORDER BY at,id'):
            kind = row['kind']
            kinds[kind] += 1
            first_kind.setdefault(kind, row['at'])
            data = json.loads(row['payload'] or '{}')
            for key in ('rating', 'likeStatus', 'like_status'):
                if key in data:
                    rating_fields[(month(row['at']), kind, key)] += 1
            if kind == 'listen_start':
                identity = (row['account_id'], row['video_id'], row['playlist_ytm_id'], row['at'])
                starts[identity] = data.get('rating')
                status = data.get('rating')
                monthly[month(row['at'])]['starts'] += 1
                monthly[month(row['at'])]['start_' + str(status)] += 1
            if kind == 'rate':
                rate_shapes[(month(row['at']), str(data.get('phase')),
                             str(data.get('success')), str(data.get('httpStatus')))] += 1
        for row in store.conn.execute('SELECT account_id,video_id,playlist_ytm_id,played_at,like_status,sources '
                                      'FROM play_events ORDER BY played_at,id'):
            identity = (row['account_id'], row['video_id'], row['playlist_ytm_id'], row['played_at'])
            known = starts.get(identity) in ('LIKE', 'DISLIKE', 'INDIFFERENT')
            counts = monthly[month(row['played_at'])]
            counts['plays'] += 1
            counts['known_starts'] += known
            counts['matching_starts'] += identity in starts
            counts['live_plays'] += 'live' in json.loads(row['sources'] or '[]')
            counts['mutable_rating_' + str(row['like_status'])] += 1
            plays.append(identity)
        queue = read(inbox_path(path))
        captures = queue['captures']
        retained = []
        for row in captures:
            if row['kind'] != 'live':
                continue
            body = row['body']
            identity = (row['account_id'], body.get('videoId'),
                        body.get('playlistContext') or body.get('playlist') or None, row['observed_at'])
            if identity in starts and starts[identity] is None:
                retained.append({'at': row['observed_at'], 'rating': body.get('likeStatus'),
                                 'metadata_verified': body.get('metadataVerified')})
        report.update(monthly={key: dict(value) for key, value in sorted(monthly.items())},
                      kinds=dict(kinds), first_kind=first_kind,
                      rate_shapes=[{'month': key[0], 'phase': key[1], 'success': key[2],
                                    'http_status': key[3], 'count': count}
                                   for key, count in sorted(rate_shapes.items())],
                      pending_capture_kinds=dict(Counter(row['kind'] for row in captures)),
                      rating_payload_fields=[{'month': month, 'kind': kind, 'field': field, 'count': count}
                                             for (month, kind, field), count in sorted(rating_fields.items())],
                      unmatched_start_ratings=[{'at': key[3], 'rating': status,
                                               'playlist_at_start': key[2],
                                               'later_playlists': [play[2] for play in plays
                                                                  if (play[0], play[1], play[3]) == (key[0], key[1], key[3])],
                                               'play_with_same_account_video_clock': any(
                                                   (play[0], play[1], play[3]) == (key[0], key[1], key[3])
                                                   for play in plays)}
                                              for key, status in starts.items() if key not in set(plays)],
                      retained_live_matching_null_start=retained,
                      matched_play_starts=sum(identity in starts for identity in plays),
                      known_play_starts=sum(starts.get(identity) in ('LIKE', 'DISLIKE', 'INDIFFERENT')
                                            for identity in plays))
        report_file('rating-history-audit.json').write_text(json.dumps(report, indent=2))


@pytest.mark.browser
def test_known_rating_chart_actual_library(page, monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setenv('YT_PLAYLIST_LISTENING_CHARTS', '1')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = time.time()
        payload = listening_analytics.build(store, now)
        assert payload is not None
        chart = store.listening_analytics.prepared('listening_edition')['feedback']
        starts = {(row['account_id'], row['video_id'], row['playlist_ytm_id'], row['at']):
                  json.loads(row['payload'] or '{}').get('rating') for row in store.conn.execute(
                      "SELECT * FROM player_events WHERE kind='listen_start' AND at<=? ORDER BY at,id", (now,))}
        known = []
        for row in store.conn.execute('SELECT * FROM play_event_subjects WHERE played_at<=?', (now,)):
            key = (row['account_id'], row['video_id'], row['playlist_ytm_id'], row['played_at'])
            status = starts[key] if key in starts else starts.get((key[0], key[1], None, key[3]))
            if status in ('LIKE', 'INDIFFERENT', 'DISLIKE'):
                known.append((day(row['played_at'], payload['timezone']), status))
        assert known
        assert chart['series'][0]['day'] == min(date for date, _ in known)
        assert chart['total']['plays'] == chart['total']['rated'] == len(known)
        assert chart['total']['liked'] == sum(status == 'LIKE' for _, status in known)
        assert sum(row['rated'] for row in chart['series']) == len(known)
        report.update(first_known=chart['series'][0]['day'], total=chart['total'], period=chart['period'], assets={})
        app = create_app(store, lambda: {}, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1100})
                page.goto(f'http://127.0.0.1:{port}/playlists')
                navigation = page.get_by_role('navigation', name='Main navigation')
                chart_link = navigation.get_by_role('link', name='Charts', exact=True)
                if not chart_link.is_visible():
                    navigation.get_by_role('button', name='Navigation menu').click()
                expect(chart_link).to_be_visible()
                chart_link.click()
                panel = page.get_by_role('region', name='Hearts and skulls', exact=True)
                expect(panel).to_be_visible()
                expect(panel.locator('.lp-legend')).to_have_text('Already likedNot liked')
                expect(panel.locator('.lp-feedback-unknown, .lp-unknown')).to_have_count(0)
                expect(panel.locator('.lp-feedback-grid > div').first.locator('.lp-caption')).to_have_text(
                    f'{len(known):,} plays with a saved rating.')
                expect(panel.locator('.lp-feedback-stat strong')).to_have_text(
                    f"{int(chart['total']['liked']/len(known)*100 + .5)}%")
                point = panel.locator('.lp-feedback-chart g[data-tip]').first
                point.hover()
                expect(page.locator('[role="tooltip"]:visible')).not_to_contain_text('unknown')
                for filename in ('listening-analytics.js', 'app-styles.css'):
                    response = page.request.get(f'http://127.0.0.1:{port}/static/{filename}')
                    assert response.status == 200
                    digest = hashlib.sha256(response.body()).hexdigest()
                    assert digest == hashlib.sha256((Path('src/yt_playlist/web/static') / filename).read_bytes()).hexdigest()
                    report['assets'][filename] = digest
                page.mouse.move(0, 0)
                for width in (1440, 1024, 1920):
                    page.set_viewport_size({'width': width, 'height': 1100})
                    page.evaluate('document.fonts.ready')
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    page.screenshot(path=report_file(f'known-rating-page-{width}.png'), full_page=True)
                    panel.screenshot(path=report_file(f'known-rating-{width}.png'))
        report_file('known-rating-chart.json').write_text(json.dumps(report, indent=2))
