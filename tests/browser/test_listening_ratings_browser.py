"""Real ratings and frozen start observations reach the main Charts stories."""
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.conftest import seed_catalog_track
from tests.rec.test_listening_editions import NOW
from yt_playlist.composition import playback_feedback
from yt_playlist.library import ratings
from yt_playlist.rec import listening_analytics


@pytest.fixture(autouse=True)
def listening_enabled(monkeypatch):
    monkeypatch.setenv('YT_PLAYLIST_LISTENING_CHARTS', '1')


def test_slow_heart_preserves_old_plays_and_marks_a_heart_without_a_same_day_play(
        store, live_app, page, request):
    iid = store.accounts.get_master_account().id
    store.settings.set_setting('listening_timezone', 'UTC')
    seed_catalog_track(store, 'slow-heart', 'Flott Flyt', 'Diskjokke', video_id='slowheartvid')
    days = ('2024-04-28', '2024-04-30', '2025-03-27')
    for day in days:
        at = datetime.fromisoformat(day).replace(hour=12, tzinfo=timezone.utc).timestamp()
        store.history.record_play_event(iid, 'slow-heart', 'slowheartvid', at)
    ratings.record_confirmed(store, iid, 'slowheartvid', 'LIKE', NOW)
    listening_analytics.build(store, NOW)
    errors = []
    page.route('https://**', lambda route: route.abort())
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': 1440, 'height': 1100})
    page.goto(live_app+'/charts')
    panel = page.locator('.le-decisions')
    expect(panel.get_by_role('heading')).to_have_text('Flott Flyt. A slowly earned heart.')
    expect(panel.locator('.le-evidence')).to_have_text(
        'You’d listened on 3 days before you gave this one a heart.')
    expect(panel.locator('.le-svg-date')).to_have_text(['Apr 28, 2024', 'Oct 24, 2026'])
    marks = panel.locator('[data-listening-day]')
    expect(marks).to_have_count(3)
    assert marks.evaluate_all('marks => marks.map(mark => mark.dataset.listeningDay)') == list(days)
    heart = panel.locator('[data-decision-day]')
    expect(heart).to_have_attribute('data-decision-day', '2026-10-24')
    # A rating-only day must have a dated heart, without inventing a play dot.
    expect(panel.locator('[data-listening-day="2026-10-24"]')).to_have_count(0)
    first = marks.first
    first.focus()
    expect(page.locator('[role="tooltip"]:visible')).to_have_text('Apr 28, 2024: 1 play')
    heart.focus()
    expect(page.locator('[role="tooltip"]:visible')).to_have_text('Oct 24, 2026: Heart')
    expect(panel.locator('[data-listening-day][title], [data-decision-day][title]')).to_have_count(0)
    page.mouse.move(0, 0)
    heart.evaluate('node => node.blur()')
    expect(page.locator('[role="tooltip"]')).not_to_have_class(re.compile(r'\bon\b'))
    page.evaluate('document.fonts.ready')
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(output / 'slow-heart-history-and-rating.png'), full_page=True)
    assert not errors, errors


@pytest.mark.parametrize('width', [1440])
def test_confirmed_choices_show_songs_and_reconcilable_totals(store, live_app, page, width, tmp_path, request):

    iid = store.accounts.get_master_account().id
    store.settings.set_setting('listening_timezone', 'UTC')
    for i in range(8):
        video = f'choicevid{i}'
        seed_catalog_track(store, f'choice-{i}', f'Song {i}', f'Artist {i}', video_id=video)
        at = NOW - (i % 3) * 86400
        # Preserve 24 real actions and eight of each kind, while exercising a
        # repeated heart, an absent heart, and the unchanged remainder totals.
        statuses = ('LIKE', 'DISLIKE', 'INDIFFERENT')
        if i == 0:
            statuses = ('LIKE', 'DISLIKE', 'LIKE', 'INDIFFERENT')
        elif i == 1:
            statuses = ('DISLIKE', 'INDIFFERENT')
        for offset, status in enumerate(statuses, start=1):
            ratings.record_confirmed(store, iid, video, status, at-(len(statuses)-offset)*100)
        for kind in ('next', 'track_exit', 'bye'):
            store.player_events.record_player_event(iid, kind, video, 20, 200, None, None, at)
    listening_analytics.build(store, NOW)
    story = store.listening_analytics.prepared('listening_edition')['stories'][0]
    assert story['family'] == 'rating_actions'
    errors = []
    page.route('https://**', lambda route: route.abort())
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': width, 'height': 1100})
    page.goto(live_app+'/charts')
    panel = page.locator('.le-rating_actions')
    expect(panel.locator('.le-evidence')).to_have_text('24 ratings and 8 skips over the past two weeks.')
    expect(panel.locator('.le-format-key span')).to_have_text(['Hearts 8', 'Skulls 8', 'Unrates 8', 'Skips 8'])
    table = panel.get_by_role('table', name='Songs with ratings and skips')
    expect(table.locator('tbody tr')).to_have_count(7)
    expect(panel.locator('.le-rating-caption')).to_have_count(0)
    expect(table.locator('tbody tr').last.locator('th')).to_have_text('2 other songs')
    remainder = table.locator('tbody tr').last
    expect(remainder.locator('td')).to_have_count(1)
    expect(remainder.get_by_role('img', name='2 hearts', exact=True)).to_be_visible()
    expect(remainder.get_by_role('img', name='2 skulls', exact=True)).to_be_visible()
    expect(remainder.get_by_role('img', name='2 unrates', exact=True)).to_be_visible()
    expect(remainder.get_by_role('img', name='2 skips', exact=True)).to_be_visible()
    expect(remainder.locator('.le-rating-count')).to_have_text(['2', '2', '2', '2'])
    for row in table.locator('tbody tr').all()[:-1]:
        expect(row.locator('a')).to_have_attribute('href', re.compile(r'https://music.youtube.com/watch\?v=choicevid\d'))
        expect(row.locator('td')).to_have_count(3)
        song = row.locator('a').inner_text()
        expect(row.locator('td').nth(0)).to_have_text(song.replace('Song', 'Artist'))
        expect(row.locator('td').nth(1).locator('time')).to_be_visible()
        labels = ['1 heart', '1 skull', '1 unrate', '1 skip']
        if song == 'Song 0':
            labels[0] = '2 hearts'
        elif song == 'Song 1':
            labels.pop(0)
        expect(row.get_by_role('img')).to_have_count(len(labels))
        for label in labels:
            mark = row.get_by_role('img', name=label, exact=True)
            expect(mark).to_be_visible()
            expect(mark).to_have_attribute('title', label)
            expect(mark.locator('svg')).to_have_attribute('aria-hidden', 'true')
        expect(row.locator('.le-rating-count')).to_have_text(['2'] if song == 'Song 0' else [])
        expect(row.locator('time')).to_have_attribute('datetime', re.compile(r'2026-10-2[234]'))
    expect(table.locator('tbody tr').filter(has=page.get_by_role('link', name='Song 0', exact=True))).to_have_count(1)
    expect(table.locator('tbody tr').filter(has=page.get_by_role('link', name='Song 1', exact=True))).to_have_count(1)
    expect(panel.locator('.le-svg-count').first).to_have_text('Actions')
    page.evaluate('document.fonts.ready')
    headers = table.locator('thead th')
    expect(headers).to_have_text(['Song', 'Artist', 'Date', 'Ratings / skips'])
    header_bounds = headers.evaluate_all('''headers => headers.map(header => {
        const range = document.createRange();
        range.selectNodeContents(header);
        const text = range.getBoundingClientRect();
        const cell = header.getBoundingClientRect();
        return {label: header.textContent, left: text.left, right: text.right,
                cellLeft: cell.left, cellRight: cell.right};
    })''')
    (tmp_path / f'choices-header-layout-{width}.json').write_text(
        json.dumps(header_bounds, indent=2) + '\n')
    for header in header_bounds:
        assert header['left'] >= header['cellLeft'] - .5, header_bounds
        assert header['right'] <= header['cellRight'] + .5, header_bounds
    for left, right in zip(header_bounds, header_bounds[1:]):
        assert right['left'] - left['right'] >= 4, header_bounds
    assert table.locator('tbody tr').evaluate_all('''rows => rows.every(row => {
        const song = row.querySelector('th').getBoundingClientRect();
        const cell = row.querySelector('td:last-child').getBoundingClientRect();
        const marks = [...row.querySelectorAll('[role="img"]')].map(mark => mark.getBoundingClientRect());
        return song.right <= cell.left + .5 && marks.every((mark, i) => {
            const icon = row.querySelectorAll('[role="img"] svg')[i].getBoundingClientRect();
            return icon.width >= 18 && icon.height >= 18 && mark.left >= cell.left &&
                mark.right <= cell.right + .5 && (!i || marks[i-1].right + 4 <= mark.left);
        });
    })''')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    panel.screenshot(path=str(Path(request.config.getoption('output')) / 'ratings-and-skips.png'),
                     animations='disabled')
    assert not errors


@pytest.mark.parametrize('width', [1440])
def test_current_genre_preferences_and_known_start_share_are_visible(store, live_app, page, width):
    iid = store.accounts.get_master_account().id
    store.settings.set_setting('listening_timezone', 'UTC')
    for i in range(9):
        seed_catalog_track(store, f'rating-{i}', f'Song {i}', f'Artist {i}', video_id=f'ratingvid{i}',
                           genre='Jazz' if i < 5 else 'House')
        ratings.record_observations(store, iid, {f'ratingvid{i}': 'LIKE'}, source='sync', now=NOW-5000)
    for i in range(36):
        at = NOW-(i%3)*86400-i*100
        store.history.record_play_event(iid, 'rating-0', 'ratingvid0', at, playlist_ytm_id='LM')
        if i < 27:
            store.player_events.record_player_event(iid, 'listen_start', 'ratingvid0', None, None, 'LM',
                json.dumps({'rating': 'LIKE' if i < 18 else 'INDIFFERENT'}), at)
    # Today's reversal cannot change the eighteen earlier LIKE start observations.
    ratings.record_confirmed(store, iid, 'ratingvid0', 'DISLIKE', NOW-20)
    payload = listening_analytics.build(store, NOW)
    assert payload['retained']['hearts'] == 8
    errors = []
    page.route('https://**', lambda route: route.abort())
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': width, 'height': 1100})
    page.goto(live_app + '/charts')
    collection = page.locator('.le-rating_genres')
    expect(collection.get_by_role('heading')).to_have_text('Your hearts span 2 genres.')
    expect(collection.locator('svg')).to_be_visible()
    expect(collection.locator('.le-rating-heart')).to_have_count(2)
    expect(collection.locator('.le-rating-skull')).to_have_count(2)
    share = page.locator('.le-rating_share')
    expect(share.locator('.le-orbit-number')).to_have_text('67%')
    expect(share.locator('.le-evidence')).to_contain_text('27 of 36 plays; 9 remain unknown')
    expect(share.locator('.le-format-key')).to_contain_text('Unknown at start 9')
    page.evaluate('document.fonts.ready')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert not errors


def test_qualified_reading_rotates_to_a_different_analysis_without_moving_the_current_page(store, monkeypatch, request):
    from yt_playlist.web import app as webapp

    clock = [NOW]
    create = webapp.create_app

    def create_clocked(*args, **kwargs):
        return create(*args, **{**kwargs, 'now_fn': lambda: clock[0]})

    monkeypatch.setattr(webapp, 'create_app', create_clocked)
    live_app = request.getfixturevalue('live_app')
    page = request.getfixturevalue('page')
    page.route('https://**', lambda route: route.abort())
    store.settings.set_setting('listening_timezone', 'UTC')
    for name in ('Ada', 'Bea', 'Cleo'):
        seed_catalog_track(store, name+'old', name+' Old song', name, video_id=name+'old')
        store.history.record_play_event(1, name+'old', name+'old', NOW-120*86400)
        store.history.record_play_event(1, name+'old', name+'old', NOW-86400)
        for i in range(5):
            key = name+str(i)
            seed_catalog_track(store, key, name+' New song '+str(i), name, video_id=key)
            store.history.record_play_event(1, key, key, NOW-(2+i%3)*86400-i*100)
    listening_analytics.build(store, NOW)
    repo = store.listening_analytics
    first = repo.prepared('listening_edition')
    assert first['stories'][0]['family'] == 'deeper'
    assert len({s['family'] for s in first['stories']}) == len(first['stories'])
    page.goto(live_app+'/charts')
    lead = page.locator('.le-lead h2')
    expect(lead).to_have_text(first['stories'][0]['title'])
    page.wait_for_timeout(1800)  # Actual visible dwell, not a direct impression POST.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        playback_feedback.drain(store, limit=128)
        with store.read_snapshot() as snapshot:
            if 'family:deeper' in snapshot.store.listening_analytics.impressions():
                break
        time.sleep(0.02)
    with store.read_snapshot() as snapshot:
        assert 'family:deeper' in snapshot.store.listening_analytics.impressions()
    seed_catalog_track(store, 'rating', 'Other song', 'Other artist', video_id='rating')
    for i in range(90):
        at = NOW-(i%3)*86400-i*100
        store.history.record_play_event(1, 'rating', 'rating', at, playlist_ytm_id='LM')
        store.player_events.record_player_event(1, 'listen_start', 'rating', None, None, 'LM',
            json.dumps({'rating': 'LIKE' if i < 60 else 'INDIFFERENT'}), at)
    clock[0] = NOW+3600
    listening_analytics.build(store, clock[0])
    assert repo.prepared('listening_edition')['id'] == first['id']
    clock[0] = NOW+21601
    listening_analytics.build(store, clock[0])
    following = repo.prepared('listening_edition')
    assert following['stories'][0]['family'] == 'liked_starts'
    assert any(s['family'] == 'deeper' for s in following['stories'])
    expect(lead).to_have_text(first['stories'][0]['title'])
    page.reload()
    expect(lead).to_have_text('How often you return to hearted songs.')


@pytest.mark.parametrize('width', [1440])
def test_sparse_rating_capture_keeps_four_useful_visible_analyses(store, live_app, page, width, request):
    from tests.rec.test_listening_editions import Repo, prepare_edition
    from tests.rec.test_listening_ratings import mixed_evidence

    payload = mixed_evidence()
    # Production partitions chronological rows. Keep every observation while
    # giving this assembled fixture the same ordering as the real calculator.
    payload['rows'].sort(key=lambda row: row[0])
    edition = prepare_edition(payload, Repo(), NOW)
    chunks, manifest = listening_analytics.partition({**payload, 'schema': 2, 'built_at': NOW})
    from yt_playlist.repos import listening_outputs
    plan = listening_outputs.prepare(chunks, json.dumps(manifest), json.dumps(edition), NOW)
    with store._lock, store.conn.atomic():
        listening_outputs.publish(store.conn, plan)
    page.route('https://**', lambda route: route.abort())
    page.set_viewport_size({'width': width, 'height': 1100})
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(live_app+'/charts?view=home')
    expect(page.locator('.le-story')).to_have_count(4)
    for story in edition['stories']:
        panel = page.locator(f'[data-story-id="{story["id"]}"]')
        panel.scroll_into_view_if_needed()
        expect(panel).to_be_visible()
        expect(panel.locator('.le-composition > svg')).to_be_visible()
    assert page.locator('.le-rating_share, .le-decisions').count() == 0
    expect(page.locator('.le-rating_genres .le-evidence')).to_contain_text('2 hearts and 6 skulls')
    assert page.locator('.le-rating_genres .le-composition > svg').evaluate('''svg => {
        const headers=[...svg.querySelectorAll(':scope > text')].slice(0,2).map(el=>el.getBBox());
        return headers[0].x+headers[0].width<headers[1].x &&
            [...svg.querySelectorAll(':scope > g')].every(row=>{
                const name=row.querySelector('.le-svg-name').getBBox();
                const counts=row.querySelector('.le-svg-count').getBBox();
                return name.x+name.width<250 && counts.x>560 && counts.x+counts.width<=720;
            });
    }''')
    # First appearances are reported as song/artist counts; the sparse rating
    # denominator remains 279 plays in the independently checked fixture.
    assert sum(day['plays'] for story in edition['stories'] if story['family'] == 'discovery'
               for day in story['discovery_days']) == 279
    expect(page.locator('.le-discovery h2')).to_have_text('10 songs. 10 artists.')
    expect(page.locator('.le-discovery .le-format-key > span')).to_have_text(['Songs 10', 'Artists 10'])
    bars = page.locator('.le-discovery .le-count-bar').evaluate_all(
        'els => els.map(el => Number(el.getAttribute("height")))')
    assert len([height for height in bars if height > 0]) == 10
    assert page.locator('.le-composition > svg').evaluate_all(
        "els => els.every(el => !/NaN|Infinity/.test(el.innerHTML))")
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert not errors
    page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
    page.wait_for_function('window.scrollY === 0')
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'sparse-four-analyses.png'), full_page=True)
