"""The Charts home and BI views share facts, with separate compositions."""
import json
import math
import re
import time
from pathlib import Path

from playwright.sync_api import expect
from tests.browser.playback_socket import mock_playback
import pytest

from tests.conftest import seed_catalog_track
from tests.home_fixture_support import publish_menu
from tests.prepared_fixture_support import prepared_template
from tests.visual_support import capture
from yt_playlist.repos import recommendation_impressions
from yt_playlist.repos import radio_provenance
from yt_playlist.rec import listening_analytics
from yt_playlist.library import ratings

NOW = 1792843200.0  # 2026-10-24 UTC


@pytest.fixture(autouse=True)
def listening_enabled(monkeypatch):
    monkeypatch.setenv('YT_PLAYLIST_LISTENING_CHARTS','1')


def prepare(store):
    store.settings.set_setting('listening_timezone','UTC')
    artists = ['Artist A','Artist B','Artist C','Boards of Canada','Floating Points','Burial',
               'Nils Frahm','Bicep','Four Tet','Jon Hopkins','Autechre','Caribou',
               'The Comet Is Coming','Portico Quartet','Nala Sinephro','Kelly Lee Owens','Skee Mask','Overmono']
    with store.conn:
        for i, artist in enumerate(artists):
            for song in range(8):
                recording = seed_catalog_track(store, f'song-{i}-{song}', f'Song {song}', artist,
                    video_id=f'video-{i}-{song}', genre='Jazz' if i%3 == 1 else 'Techno')
                store.discovery.repository.retain_track_source(recording, f'video-{i}-{song}',
                    NOW-100*86400, store.discovery._origin('discovery'))
        store.playlists.mark_generated_playlist('PLZ')
        radio_provenance.remember(store.conn, 'radio')
        player_rows = []
        for ago in range(84):
            for i in range(len(artists)):
                count = max(0,round(2 + 2*math.sin(ago/(4+i%5) + i) - (ago%7 == 0)))
                for j in range(count):
                    song = min(7,(83-ago)//(6+i%7))
                    at = NOW-ago*86400-i*1000-j*100
                    playlist = ['PLZ', 'OLAK5uy_album', 'radio', 'LM'][(ago+i) % 4]
                    video = f'video-{i}-{song}'
                    store.history.record_play_event(1,f'song-{i}-{song}',video,at,playlist_ytm_id=playlist,
                                                    publish_progress=False)
                    player_rows.append((1, 'listen_start', video, None, None, playlist,
                                        'LIKE' if ago%3 else 'INDIFFERENT', at))
                    for offset in (0,30):
                        player_rows.append((1, 'tick', video, offset, 200, playlist, None, at+offset))
        store.conn.executemany(
            'INSERT INTO player_events(account_id, kind, video_id, position, duration, '
            'playlist_ytm_id, rating_status, at) VALUES (?,?,?,?,?,?,?,?)',
            player_rows,
        )
    ratings.record_confirmed(store,1,'video-0-0','LIKE',NOW-86400)
    ratings.record_confirmed(store,1,'video-1-0','DISLIKE',NOW-86400)
    assert listening_analytics.build(store,NOW+60)
    store.settings.set_setting('last_sync_at','1')
    store.settings.set_setting('onboard_dismissed','1')


@pytest.fixture(scope='module')
def charts_history_template(_pristine_current_schema):
    def build(source):
        started = time.perf_counter()
        identity = source.accounts.upsert_account('main', None, True)
        assert identity == 1
        source.playlists.upsert_playlist(identity, 'PLZ', 'Old Mix', 3, 'h', 0.0)
        from tests.store_fixture_support import use_native_sql_calls
        with pytest.MonkeyPatch.context() as patch:
            use_native_sql_calls(patch)
            patch.setenv('YT_PLAYLIST_LISTENING_CHARTS', '1')
            prepare(source)
        assert source.tracks.repository.source_count() == 144
        assert not recommendation_impressions.counts(source.conn, recommendation_impressions.EDITORIAL)
        return {'build_seconds': time.perf_counter() - started,
                'plays': len(source.history.play_events_since(0))}

    with prepared_template(_pristine_current_schema, build) as template:
        yield template


@pytest.fixture
def prepared_charts_app(request, store, charts_history_template, listening_enabled, record_property):
    started = time.perf_counter()
    receipt = charts_history_template.restore(store)
    record_property('charts_clone_seconds', time.perf_counter() - started)
    record_property('charts_source_build_seconds', receipt['build_seconds'])
    record_property('charts_source_identity', str(charts_history_template.source.conn._policy_memory_key))
    assert len(store.history.play_events_since(0)) == receipt['plays']
    assert not recommendation_impressions.counts(store.conn, recommendation_impressions.EDITORIAL)
    # Account, confirmed playlist and retained files are restored before startup.
    live_app = request.getfixturevalue('live_app')
    started = time.perf_counter()
    yield live_app
    record_property('charts_live_consumer_seconds', time.perf_counter() - started)
    assert not recommendation_impressions.counts(charts_history_template.source.conn, recommendation_impressions.EDITORIAL)


@pytest.mark.parametrize('width', [1440])
def test_charts_home_and_analytics_ranges_and_shared_styles(prepared_charts_app,store,page,width,request):
    live_app = prepared_charts_app
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    mock_playback(page, {'connected': True})
    page.set_viewport_size({'width':width,'height':1100})
    page.goto(live_app + '/charts')
    panel = page.get_by_role('region',name='Listening journal',exact=True)
    expect(panel.locator('.le-lead')).to_be_visible()
    feedback = panel.get_by_role('region', name='Hearts and skulls', exact=True)
    expect(feedback).to_be_visible()
    expect(feedback.locator('.lp-feedback-chart rect')).to_have_count(84 * 2)
    expect(feedback.locator('.lp-legend')).to_have_text('Already likedNot liked')
    expect(feedback.locator('.lp-rating-row:visible')).to_have_count(2)
    assert feedback.locator('svg path').evaluate_all("paths => paths.every(path => !/NaN|Infinity/.test(path.getAttribute('d')))")
    feedback.screenshot(path=str(Path(request.config.getoption('output')) / 'charts-home-feedback.png'))
    page.evaluate("scrollTo({top:0,behavior:'instant'})")
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'charts-home-tabs.png'), full_page=True)
    page.set_viewport_size({'width': 1024, 'height': 1100})
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'charts-home-1024.png'), full_page=True)
    page.set_viewport_size({'width': width, 'height': 1100})
    assert 1 <= panel.locator('.le-story').count() <= 4
    assert panel.locator('.le-composition svg, .le-bands').count() > 0
    assert panel.locator('.le-art, .le-description, .le-source').count() == 0
    assert panel.locator('img, image').evaluate_all("els => els.every(el => el.closest('.le-song-play, .le-mini-play, .le-backdrop'))")
    assert panel.locator('.le-copy').first.locator(':scope > :first-child').evaluate('el => el.tagName') == 'H2'
    assert panel.locator('.le-composition path').count() > 20
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), page.locator('body *').evaluate_all(
        'els => els.filter(e => e.getBoundingClientRect().right > innerWidth + 1).slice(0,8).map(e => e.className)')
    typography = panel.locator('h2').first.evaluate('(el) => getComputedStyle(el).fontFamily')
    assert 'Georgia' not in typography and 'Palatino' not in typography
    assert panel.locator('.lp-controls').count() == 0
    assert panel.locator('.le-masthead, .le-open, figcaption').count() == 0
    story_link = panel.locator('h2 .le-story-link').first.get_attribute('href')
    assert 'window=all' in story_link and 'start=' not in story_link and 'end=' not in story_link
    play=panel.locator(':is(.le-song-play, .le-mini-play) > .pl-play').first
    expect(play).to_have_attribute('href', re.compile(r'https://music.youtube.com/watch\?v=video-'))
    expect(play).to_have_attribute('target','_blank')
    page.evaluate('document.fonts.ready')
    expect(play).to_have_css('opacity','0')
    # Locator hover retries can start a new smooth scroll after checking stability.
    # Position once, then hit-test a settled center before moving the real mouse.
    play.evaluate("el => el.scrollIntoView({behavior: 'instant', block: 'center'})")
    point = play.evaluate('''el => new Promise((resolve, reject) => {
        let previous, stableFrames = 0, frame;
        const samples = [];
        const timeout = setTimeout(() => {
            cancelAnimationFrame(frame);
            reject(new Error('Play link did not settle at a hit-tested center: ' +
                JSON.stringify(samples)));
        }, 5000);
        const sample = at => {
            const rect = el.getBoundingClientRect();
            const x = rect.x + rect.width / 2, y = rect.y + rect.height / 2;
            const hit = document.elementFromPoint(x, y);
            const onLink = hit !== null && (hit === el || el.contains(hit));
            const position = [rect.x, rect.y, rect.width, rect.height, scrollX, scrollY];
            const unchanged = previous && position.every((value, i) => value === previous[i]);
            const ready = el.isConnected && rect.width > 0 && rect.height > 0 && onLink;
            stableFrames = ready ? (unchanged ? stableFrames + 1 : 1) : 0;
            samples.push({at, position, connected: el.isConnected, onLink,
                hit: hit && {tag: hit.tagName, class: hit.getAttribute('class')}});
            if (samples.length > 6) samples.shift();
            previous = position;
            if (stableFrames === 3) {
                clearTimeout(timeout);
                resolve({x, y});
            } else {
                frame = requestAnimationFrame(sample);
            }
        };
        frame = requestAnimationFrame(sample);
    })''')
    page.mouse.move(point['x'], point['y'])
    expect(play).to_have_css('opacity','1')
    page.mouse.move(0,0)
    expect(play).to_have_css('opacity','0')
    assert panel.locator('.le-song-thread').evaluate_all('''rows => rows.every(row => {
        const sleeve=row.querySelector('.le-song-sleeve'), trace=row.querySelector('.le-thread-fill').getBBox();
        if (!sleeve) return true;
        const box=sleeve.getBBox();
        return Math.abs(box.y+box.height-trace.y-trace.height)<.1 && box.x+box.width<trace.x;
    })''')
    capture(panel, path=f'/tmp/tuneconsole-listening-editorial-{width}.png',animations='disabled')
    page.locator('.chart-views').get_by_role('button',name='Listening analytics',exact=True).click()
    charts = page.locator('[data-listening-analytics]')
    expect(charts.locator('.lp-summary')).to_be_visible()
    page.evaluate("scrollTo({top:0,behavior:'instant'})")
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'charts-analytics-tabs.png'), animations='disabled')
    expect(charts.locator('.lp-card:visible')).to_have_count(2)
    expect(charts.get_by_role('region', name='Listening formats', exact=True)).to_have_count(0)
    expect(charts.get_by_role('region', name='Hearts and skulls', exact=True)).to_have_count(0)
    expect(charts.get_by_role('heading', name='Period details', exact=True)).to_have_count(0)
    expect(charts.get_by_role('heading', name='Recordings behind the selection', exact=True)).to_have_count(0)
    expect(charts.get_by_role('button', name='Export CSV', exact=True)).to_have_count(0)
    discovery = charts.get_by_role('region', name='Discovery listening')
    expect(discovery.locator('.lp-discovery-strip')).to_have_count(2)
    expect(discovery.locator('.lp-strip-label > span')).to_have_text([
        'New songs heard', 'New artists heard'])
    expect(discovery.locator('.lp-new-recent')).to_have_count(0)
    cohort = discovery.locator('.lp-cohort')
    expect(cohort).to_be_visible()
    expect(cohort.get_by_role('heading')).to_have_text('Repeat listens to Discovery songs')
    expect(cohort.locator('.lp-return-grid')).to_be_visible()
    expect(cohort.locator('.lp-return-row').first).to_have_text('0')
    expect(cohort.locator('.lp-return-column').first).to_have_text('0')
    expect(cohort.locator('table, .lp-cohort-bar, .lp-cohort-key, p')).to_have_count(0)
    expect(charts.get_by_text('Timezone', exact=True)).to_have_count(0)
    assert charts.evaluate('el => { const c=Alpine.$data(el).result.cohorts; return c.columns.every((col,i)=>c.rows.reduce((n,row)=>n+row.cells[i],0)===col.observed); }')
    cohort.screenshot(path=str(Path(request.config.getoption('output')) / 'charts-return-cohort-1440.png'))
    page.set_viewport_size({'width':1024,'height':1100})
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    cohort.screenshot(path=str(Path(request.config.getoption('output')) / 'charts-return-cohort-1024.png'))
    page.set_viewport_size({'width':width,'height':1100})
    expect(discovery.get_by_text('Additions to an established recorded history.', exact=True)).to_have_count(0)
    assert not any('%' in value for value in discovery.locator('.lp-axis, .lp-strip-label').all_text_contents())
    assert discovery.locator('.lp-discovery-line').evaluate_all('''paths => paths.every(path =>
        path.getAttribute('d').startsWith('M') && !/NaN|Infinity/.test(path.getAttribute('d')))''')
    expect(discovery.locator('.lp-discovery-dot:visible')).to_have_count(0)
    expect(charts.locator('.lp-history-row')).to_have_count(18)
    expect(charts.locator('.lp-filter-disclosure, .lp-active-filters, .lp-selection, .lp-resolution')).to_have_count(0)
    expect(charts.get_by_role('group', name='Listening history units')).to_have_count(0)
    expect(charts.get_by_role('button', name='Clear filters', exact=True)).to_have_count(0)
    expect(charts.get_by_text('Hover a history, or use left and right keys, to compare the same period across every row.', exact=True)).to_have_count(0)
    expect(charts.get_by_text('Daily history entries count each song once per date; plays count each listen.', exact=True)).to_have_count(0)
    history_window = page.get_by_role('group', name='Listening history window', exact=True)
    expect(history_window).to_be_visible()
    assert history_window.evaluate("el => !!el.closest('.library-head-actions')")
    expect(history_window.get_by_role('button')).to_have_text(['All time', '90d', '30d', '7d'])
    expect(charts.get_by_role('heading', name='Listening analytics', exact=True)).to_have_count(0)
    expect(page.get_by_text('Listening activity, discovery, formats and feedback.', exact=True)).to_have_count(0)
    expect(page.get_by_text('Choose dates and filters to compare your listening.', exact=True)).to_have_count(0)
    expect(page.get_by_role('button', name='Custom dates', exact=True)).to_have_count(0)
    expect(charts.locator('input[type=date]')).to_have_count(0)
    expect(charts.get_by_label('Compare with the previous period', exact=True)).to_have_count(0)
    expect(charts.locator('.lp-comparison')).to_have_count(0)
    charts.get_by_label('Compare listening series', exact=True).select_option('genre')
    expect(charts.locator('.lp-history-name')).to_have_text(['Techno', 'Jazz'])
    charts.get_by_label('Compare listening series', exact=True).select_option('artist')
    expect(charts.locator('.lp-history-row')).to_have_count(18)
    for label, value in [('7d', '7d'), ('30d', '30d'), ('90d', '90d'), ('All time', 'all'), ('7d', '7d')]:
        history_window.get_by_role('button', name=label, exact=True).click()
        expect(history_window.get_by_role('button', name=label, exact=True)).to_have_attribute('aria-pressed','true')
        page.wait_for_function("value => { const chart=Alpine.$data(document.querySelector('[data-listening-analytics]')); return chart.window === value && !chart.busy; }", arg=value)
    charts.get_by_label('Time grouping',exact=True).select_option('day')
    page.wait_for_function("() => { const chart=Alpine.$data(document.querySelector('[data-listening-analytics]')); return !chart.busy && chart.result.series.length === 7; }")
    page.go_back()
    expect(charts.get_by_label('Time grouping',exact=True)).to_have_value('auto')
    page.go_forward()
    expect(charts.get_by_label('Time grouping',exact=True)).to_have_value('day')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), page.locator('body *').evaluate_all(
        'els => els.filter(e => e.getBoundingClientRect().right > innerWidth + 1).slice(0,8).map(e => e.className)')
    capture(charts, path=f'/tmp/tuneconsole-listening-charts-{width}.png')
    page.get_by_role('button',name='Top songs',exact=True).click()
    expect(page.locator('.chart-panel:visible table')).to_be_visible()
    expect(page.locator('.chart-window a.on')).to_have_text('7d')
    expect(page.locator('.chart-window:visible a')).to_have_text(['All time', '90d', '30d', '7d'])
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'charts-songs-tabs.png'), animations='disabled')
    assert not errors, errors


def test_story_compositions_on_resize(prepared_charts_app, store, page, request):
    from tests.chart_gallery import story_samples

    edition = store.listening_analytics.prepared('listening_edition')
    edition['stories'] = [
        dict(story, id=story['visual'], family=story['visual'], evidence='October 1–7', url='/charts?view=analytics')
        for story in story_samples()[:4]
    ]
    store.listening_analytics.publish(json.dumps(edition), NOW + 60, 'listening_edition')
    page.goto(prepared_charts_app + '/charts?view=home')
    expect(page.locator('.le-weave-layer')).to_have_count(3)
    expect(page.locator('.le-weave-thread')).to_have_count(39)
    expect(page.locator('.le-orbit-arc')).to_have_count(14)
    expect(page.locator('.le-orbit-echo')).to_have_count(42)
    expect(page.locator('.le-orbit-rib')).to_have_count(0)
    expect(page.locator('.le-subject-key .pl-play')).to_have_count(3)
    expect(page.locator('.le-choice-shape')).to_have_count(22)
    expect(page.locator('.le-decisions [data-decision-day]')).to_have_attribute('data-decision-day', '2026-10-06')
    expect(page.locator('.le-song-thread')).to_have_count(3)
    expect(page.locator('.le-thread')).to_have_count(27)
    expect(page.locator('.le-score .le-score-note')).to_have_count(14)
    page.evaluate('document.fonts.ready')
    output = Path(request.config.getoption('output'))
    for width in (1024, 1440, 1920):
        page.set_viewport_size({'width': width, 'height': 1080})
        page.evaluate("window.scrollTo({top:0,behavior:'instant'})")
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        capture(page, path=output / f'stories-{width}.png', full_page=True, animations='disabled')
        if width == 1440:
            for story in edition['stories']:
                visual = story['visual']
                capture(page.locator(f'.le-{visual} .le-composition'),
                        path=output / f'story-{visual}.png', animations='disabled')
    layer = page.locator('.le-weave-layer').first
    layer.focus()
    expect(layer).to_be_focused()
    expect(layer).to_have_attribute('aria-label', re.compile('Albums: 66 minutes'))


@pytest.mark.parametrize('family', ['rating_actions'])
def test_home_keeps_hearts_chart_next_to_ratings_when_stories_move(prepared_charts_app, store, page, request, family):
    edition = store.listening_analytics.prepared('listening_edition')
    if family == 'liked_starts':
        edition['stories'] = [story for story in edition['stories'] if story['family'] != 'rating_actions']
    else:
        # Keep both rating stories in this placement fixture: the dated
        # choices story must take precedence over the liked-at-start story.
        dated = {**next(story for story in edition['stories'] if story['family'] == 'liked_starts'),
                 'id': 'ratings:changes', 'family': 'rating_actions', 'visual': 'rating_actions',
                 'title': 'The choices you made.', 'rating_tracks': [],
                 'rating_days': [{'day': '2026-10-23', 'hearts': 3, 'skulls': 1, 'clears': 0, 'skips': 2}],
                 'rating_counts': {'hearts': 3, 'skulls': 1, 'clears': 0, 'skips': 2}}
        edition['stories'].append(dated)
    anchor = next(story for story in edition['stories'] if story['family'] == family)
    others = [story for story in edition['stories'] if story is not anchor]
    page.set_viewport_size({'width': 1440, 'height': 1100})
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    for position in (0, 1, len(others), None):
        stories = list(others)
        if position is not None:
            stories.insert(position, anchor)
        edition['stories'] = stories
        store.listening_analytics.publish(json.dumps(edition), NOW + 60, 'listening_edition')
        page.goto(prepared_charts_app + '/charts?view=home')
        feedback = page.get_by_role('region', name='Hearts and skulls', exact=True)
        expect(feedback).to_have_count(1)
        expect(feedback).to_be_visible()
        expect(feedback.locator('.lp-feedback-chart rect')).to_have_count(84 * 2)
        assert page.locator('.le-story').evaluate_all('els => els.map(el => el.dataset.storyId)') == [
            story['id'] for story in stories]
        if position is not None:
            related = page.locator(f'[data-story-id="{anchor["id"]}"]')
            assert related.evaluate("el => el.nextElementSibling.querySelector('[data-listening-feedback]') !== null")
            page.evaluate('document.fonts.ready')
            page.locator('.listening-edition').screenshot(
                path=str(Path(request.config.getoption('output')) / f'hearts-{family}-placement-{position}.png'))
        else:
            fallback = next((story for story in stories if story['family'] == 'liked_starts'), None)
            if fallback:
                related = page.locator(f'[data-story-id="{fallback["id"]}"]')
                assert related.evaluate("el => el.nextElementSibling.querySelector('[data-listening-feedback]') !== null")
            else:
                assert page.locator('.le-feedback').evaluate('el => el.nextElementSibling === null')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert not errors, errors


@pytest.mark.parametrize('days,expected', [(40, '2026-09-14')])
def test_new_install_discovery_range_ignores_imported_spotify_years(live_app, store, page, request, days, expected):
    from datetime import datetime, timezone
    from yt_playlist.controllers.worker_executions import WorkerExecutions
    from yt_playlist.core.paths import logs_dir
    from yt_playlist.core.worker_ledger import WorkerLedger

    iid = store.accounts.upsert_account('main', None, True)
    store.settings.set_setting('listening_timezone', 'UTC')
    seed_catalog_track(store, 'familiar', 'Familiar song', 'Familiar artist', video_id='familiar-video')
    old = datetime(2016, 10, 24, 12, tzinfo=timezone.utc).timestamp()
    store.history.import_spotify_listens(iid, [('spotify:track:old', old, 'Familiar artist', 'familiar')])
    started = NOW-days*86400
    executions = WorkerExecutions(WorkerLedger(logs_dir() / 'worker-executions'), now=lambda: started)
    executions.run('discovery', lambda: {'scanned': 0})
    store.discovery.upsert_discovered_track('new song|new artist', 'new-video', 'New song', 'New artist',
        None, None, None, None, 'radio:familiar-video', NOW)
    store.history.record_play_event(iid, 'new song|new artist', 'new-video', NOW+1)
    assert listening_analytics.build(store, NOW+60)['discovery_start'] == expected

    page.set_viewport_size({'width': 1440, 'height': 1100})
    page.goto(live_app+'/charts')
    page.get_by_role('button', name='Listening analytics', exact=True).click()
    page.get_by_role('group', name='Listening history window', exact=True).get_by_role('button', name='All time', exact=True).click()
    charts = page.locator('[data-listening-analytics]')
    discovery = charts.get_by_role('region', name='Discovery listening', exact=True)
    expect(discovery).to_be_visible()
    page.wait_for_function("() => { const c=Alpine.$data(document.querySelector('[data-listening-analytics]')); return !c.busy && c.window==='all'; }")
    assert charts.evaluate('el => [Alpine.$data(el).result.start, Alpine.$data(el).result.discovery.start]') == [
        '2016-10-24', expected]
    assert charts.evaluate('el => Alpine.$data(el).result.discovery.total.new_tracks') == 1
    expect(discovery.locator('.lp-standalone-axis span').first).to_have_text('Oct 24' if days == 0 else 'Sep 14')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.screenshot(path=str(Path(request.config.getoption('output')) / f'new-install-discovery-{days}.png'), full_page=True)


def test_discovery_timeline_starts_at_generation_with_imported_history(prepared_charts_app, store, page, request):
    from datetime import datetime, timezone
    store.history.record_history_plays(1, datetime(2001, 1, 1, tzinfo=timezone.utc).timestamp(),
                                     ['song-0-0'], source_timezone='UTC')
    payload = listening_analytics.build(store, NOW+60)
    assert payload['discovery_start'] == '2026-07-16'  # Generated 100 days before the fixture's today.
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': 1440, 'height': 1100})
    page.goto(prepared_charts_app+'/charts')
    page.get_by_role('button', name='Listening analytics', exact=True).click()
    charts = page.locator('[data-listening-analytics]')
    discovery = charts.get_by_role('region', name='Discovery listening', exact=True)
    expect(discovery).to_be_visible()
    page.get_by_role('group', name='Listening history window', exact=True).get_by_role('button', name='All time', exact=True).click()
    page.wait_for_function("() => { const c=Alpine.$data(document.querySelector('[data-listening-analytics]')); return !c.busy && c.window==='all'; }")
    assert charts.evaluate("el => { const r=Alpine.$data(el).result; return [r.start,r.period,r.discovery.start,r.discovery.period]; }") == [
        '2001-01-01', 'month', '2026-07-16', 'day']
    expect(discovery.locator('.lp-standalone-axis span').first).to_have_text('Jul 16')
    expect(discovery.locator('.lp-standalone-axis span').last).to_have_text('Oct 24')
    discovery.locator('.lp-new-tracks svg').focus()
    expect(discovery.locator('.lp-new-tracks .lp-discovery-dot')).to_have_attribute('cx', '600')
    for width in (1440, 1024):
        page.set_viewport_size({'width': width, 'height': 1100})
        page.evaluate('document.fonts.ready')
        assert discovery.locator('.lp-discovery-chart > svg').evaluate_all(
            'els => els.every(el => el.getBoundingClientRect().height === 150)')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        discovery.screenshot(path=str(Path(request.config.getoption('output')) / f'discovery-start-{width}.png'))
        page.screenshot(path=str(Path(request.config.getoption('output')) / f'discovery-start-page-{width}.png'), full_page=True)
    charts.get_by_label('Time grouping', exact=True).select_option('month')
    page.wait_for_function("() => { const c=Alpine.$data(document.querySelector('[data-listening-analytics]')); return !c.busy && c.result.discovery.period==='month'; }")
    expect(discovery.locator('.lp-standalone-axis span').first).to_have_text('Jul 1')
    discovery.locator('.lp-new-tracks svg').focus()
    expect(discovery.locator('.lp-new-tracks .lp-discovery-dot')).to_have_attribute('cx', '600')
    page.get_by_role('group', name='Listening history window', exact=True).get_by_role('button', name='7d', exact=True).click()
    page.wait_for_function("() => { const c=Alpine.$data(document.querySelector('[data-listening-analytics]')); return !c.busy && c.window==='7d'; }")
    assert charts.evaluate('el => Alpine.$data(el).result.discovery.start') == '2026-10-18'
    assert not errors, errors


def test_return_grid_shows_counts_and_explains_age_and_repeat_buckets(prepared_charts_app, page, request):
    page.goto(prepared_charts_app + '/charts?view=analytics&window=7d&period=day')
    chart = page.locator('[data-listening-analytics]')
    grid = chart.locator('.lp-return-grid')
    expect(grid).to_be_visible()
    expect(grid.locator('.lp-return-row').first).to_have_text('0')
    assert any('–' in text for text in grid.locator('.lp-return-row').all_text_contents())
    assert any('–' in text for text in grid.locator('.lp-return-column').all_text_contents())
    point = grid.locator('.is-populated').first
    details = point.get_attribute('aria-label')
    assert 'repeat listens' in details and 'songs of' in details
    point.hover()
    expect(page.locator('[role="tooltip"]:visible')).to_have_text(details)
    point.focus()
    expect(page.locator('[role="tooltip"]:visible')).to_have_text(details)
    chart.get_by_label('Time grouping', exact=True).focus()
    page.mouse.move(0, 0)
    for width in (1440, 1024):
        page.set_viewport_size({'width': width, 'height': 1100})
        assert grid.evaluate('el => el.scrollWidth <= el.clientWidth')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        grid.screenshot(path=str(Path(request.config.getoption('output')) / f'discovery-repeat-grid-{width}.png'))


def test_discovery_counts_first_listens_not_replays_or_catalog_additions(prepared_charts_app, store, page, request):
    recording = seed_catalog_track(store, 'first-listen', 'First listen', 'First-listen artist', video_id='first-listen-video')
    store.discovery.repository.retain_track_source(recording, 'first-listen-video', NOW-86400, store.discovery._origin('discovery'))
    seed_catalog_track(store, 'unplayed-addition', 'Not played', 'Unplayed artist', video_id='unplayed-video')
    seed_catalog_track(store, 'dated-history', 'Already heard', 'Known artist', video_id='dated-video')
    seed_catalog_track(store, 'library-first', 'Library song', 'Library artist', video_id='library-video')
    store.history.record_play_event(1, 'library-first', 'library-video', NOW-3000)
    store.history.record_history_plays(1, NOW - 2 * 86400, ['dated-history'], source_timezone='UTC')
    store.history.record_play_event(1, 'dated-history', 'dated-video', NOW - 3600)
    for index in range(10):
        at = NOW - 7200 + index * 600
        store.history.record_play_event(1, 'first-listen', 'first-listen-video', at)
        store.history.record_play_event(1, 'song-0-7', 'video-0-7', at + 300)
    payload = listening_analytics.build(store, NOW + 60)
    rows = [dict(zip(payload['columns'], row)) for row in payload['rows']]
    heard = [row for row in rows if row['track'] == 'first-listen']
    assert sum(row['plays'] for row in heard) == 10
    assert sum(row['new_tracks'] for row in heard) == 1
    assert sum(row['new_artists'] for row in heard) == 1
    assert not any(row['track'] == 'unplayed-addition' for row in rows)
    assert sum(row['new_tracks'] for row in rows if row['track'] == 'dated-history') == 0
    from datetime import date, timedelta
    since = (date.fromisoformat(payload['today']) - timedelta(days=6)).isoformat()
    expected = [sum(row[key] for row in rows if since <= row['day'] <= payload['today'])
                for key in ('discovery_tracks', 'discovery_artists')]
    assert 'cohort' not in payload['catalog']['library-first']
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': 1440, 'height': 1100})
    page.goto(prepared_charts_app + '/charts?view=analytics&window=7d&period=day')
    charts = page.locator('[data-listening-analytics]')
    discovery = charts.get_by_role('region', name='Discovery listening')
    expect(discovery).to_be_visible()
    expect(discovery.locator('.lp-strip-label > span')).to_have_text([
        'New songs heard', 'New artists heard'])
    expect(discovery.locator('.lp-strip-label > strong')).to_have_count(0)
    assert charts.evaluate('el => { const t=Alpine.$data(el).result.discovery.total; return [t.new_tracks,t.new_artists]; }') == expected
    cohort = discovery.locator('.lp-cohort')
    expect(cohort.get_by_role('heading')).to_have_text('Repeat listens to Discovery songs')
    expect(cohort.locator('.lp-return-heading strong')).to_have_text(str(expected[0]))
    assert charts.evaluate('el => { const c=Alpine.$data(el).result.cohorts; return c.columns.every((col,i)=>c.rows.reduce((n,row)=>n+row.cells[i],0)===col.observed); }')
    # Nine same-day replays belong in a real repeat-count bucket, not a count
    # of distinct later dates. The one-song introduction stays one song.
    expect(cohort.locator('.lp-return-row')).to_contain_text(['0', '1', '2–3', '4–7', '8–15'])
    expect(cohort.locator('table, .lp-cohort-bar, .lp-cohort-key, p')).to_have_count(0)
    assert charts.evaluate('el => { const r=Alpine.$data(el).result; return r.cohorts.introduced === r.discovery.total.new_tracks; }')
    assert all(value.isdigit() for value in discovery.locator('.lp-axis').all_text_contents())
    expect(discovery.locator('.section-note, .lp-caption, .lp-new-recent')).to_have_count(0)
    plot = discovery.locator('.lp-new-tracks svg')
    readout = discovery.locator('.lp-discovery-readout')
    expect(discovery.locator('.lp-discovery-dot:visible')).to_have_count(0)
    box = plot.bounding_box()
    plot.hover(position={'x': box['width'] - 1, 'y': box['height'] / 2})
    expect(readout).to_have_text('Oct 24, 2026 · 1 new song · 1 new artist')
    expect(discovery.locator('.lp-discovery-dot:visible')).to_have_count(2)
    expect(discovery.locator('.lp-discovery-cursor')).to_have_count(2)
    assert discovery.locator('.lp-discovery-cursor').evaluate_all(
        'els => els.every(el => el.getAttribute("x1") === "600")')
    page.mouse.move(0, 0)
    expect(readout).to_be_empty()
    expect(discovery.locator('.lp-discovery-dot:visible')).to_have_count(0)
    plot.focus()
    expect(readout).to_have_text('Oct 24, 2026 · 1 new song · 1 new artist')
    plot.press('ArrowLeft')
    expect(readout).to_contain_text('Oct 23, 2026')
    assert discovery.locator('.lp-discovery-cursor').evaluate_all(
        'els => els.every(el => el.getAttribute("x1") === "500")')
    plot.press('ArrowRight')
    expect(readout).to_have_text('Oct 24, 2026 · 1 new song · 1 new artist')
    artist_plot = discovery.locator('.lp-new-artists svg')
    artist_box = artist_plot.bounding_box()
    artist_plot.hover(position={'x': artist_box['width'] - 1, 'y': artist_box['height'] / 2})
    expect(readout).to_have_text('Oct 24, 2026 · 1 new song · 1 new artist')
    artist_plot.focus()
    page.mouse.move(0, 0)
    expect(readout).to_have_text('Oct 24, 2026 · 1 new song · 1 new artist')
    artist_plot.press('ArrowLeft')
    expect(readout).to_contain_text('Oct 23, 2026')
    for period in ('week', 'month'):
        charts.get_by_label('Time grouping', exact=True).select_option(period)
        page.wait_for_function("period => { const chart=Alpine.$data(document.querySelector('[data-listening-analytics]')); return !chart.busy && chart.result.period === period; }", arg=period)
        expect(readout).to_be_empty()
        assert charts.evaluate('el => { const t=Alpine.$data(el).result.discovery.total; return [t.new_tracks,t.new_artists]; }') == expected
        assert charts.evaluate('el => { const r=Alpine.$data(el).result; return r.cohorts.introduced === r.discovery.total.new_tracks; }')
        assert all(value.isdigit() for value in discovery.locator('.lp-axis').all_text_contents())
    charts.get_by_label('Listening measure', exact=True).select_option('share')
    page.wait_for_function("() => { const chart=Alpine.$data(document.querySelector('[data-listening-analytics]')); return !chart.busy && chart.result.measure === 'share'; }")
    assert charts.evaluate('el => { const t=Alpine.$data(el).result.discovery.total; return [t.new_tracks,t.new_artists]; }') == expected
    assert not any('%' in text for text in discovery.locator('text, .lp-strip-label').all_text_contents())
    charts.get_by_label('Time grouping', exact=True).focus()
    page.mouse.move(0, 0)
    for width in (1440, 1024):
        page.set_viewport_size({'width': width, 'height': 1100})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        charts.screenshot(path=str(Path(request.config.getoption('output')) / f'first-recorded-listens-{width}.png'))
    assert not errors, errors


def test_home_discovery_counts_show_the_recent_burst(prepared_charts_app, store, page, request):
    edition = store.listening_analytics.prepared('listening_edition')
    source = edition['stories'][0]
    additions = [
        {'day': f'2026-10-{day}', 'new_tracks': tracks, 'new_artists': artists, 'plays': 40, 'artist_plays': 32}
        for day, tracks, artists in ((16, 3, 0), (17, 1, 0), (23, 5, 2), (24, 12, 6))]
    story = {**source, 'id': 'discovery:recent', 'family': 'discovery', 'visual': 'discovery',
             'title': '21 songs. 8 artists.', 'evidence': 'First appearances in your recorded listening history over the past 14 days. You may have heard them before.',
             'since': '2026-10-11', 'until': '2026-10-25', 'discovery_days': additions}
    edition['stories'] = [*edition['stories'][:2], story]
    store.listening_analytics.publish(json.dumps(edition), NOW + 60, 'listening_edition')
    page.set_viewport_size({'width': 1440, 'height': 1100})
    page.goto(prepared_charts_app + '/charts')
    panel = page.locator('.le-discovery')
    expect(panel.get_by_role('heading')).to_have_text('21 songs. 8 artists.')
    expect(panel.locator('.le-format-key > span')).to_have_text(['Songs 21', 'Artists 8'])
    expect(panel.locator('.le-count-day')).to_have_count(28)
    bars = panel.locator('.le-count-bar').evaluate_all('els => els.map(el => Number(el.getAttribute("height")))')
    assert max(bars) == 160 and bars[-2] == 160 and bars[-1] == 80
    assert not any('%' in text for text in panel.locator('.le-svg-count').all_text_contents())
    last_song = panel.get_by_label('Oct 24: 12 songs first recorded; 40 plays (30%)', exact=True)
    last_song.hover()
    expect(page.locator('[role="tooltip"]:visible')).to_contain_text('12 songs first recorded')
    last_artist = panel.get_by_label('Oct 24: 6 artists first recorded; 32 plays with known artists (19%); 40 total plays', exact=True)
    last_artist.focus()
    expect(page.locator('[role="tooltip"]:visible')).to_contain_text('6 artists first recorded')
    assert panel.evaluate('el => Math.abs(el.getBoundingClientRect().width - el.parentElement.getBoundingClientRect().width) < 1')
    assert panel.locator('svg').bounding_box()['height'] < 350
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'discovery-counts-full.png'), full_page=True)


@pytest.mark.parametrize('initial_window', ['90d'])
def test_reset_restores_initial_analytics_range_and_display(prepared_charts_app, page, initial_window):
    path = '/charts?view=analytics' + ('&window=90d' if initial_window == '90d' else '')
    page.goto(prepared_charts_app + path)
    charts = page.locator('[data-listening-analytics]')
    expect(charts.locator('.lp-summary')).to_be_visible()
    original = charts.evaluate('el => Alpine.$data(el).result')
    ranges = page.get_by_role('group', name='Listening history window')
    ranges.get_by_role('button', name='7d', exact=True).click()
    charts.get_by_label('Time grouping', exact=True).select_option('week')
    charts.get_by_label('Listening measure', exact=True).select_option('minutes')
    charts.get_by_label('Compare listening series', exact=True).select_option('genre')
    expect(charts.locator('.lp-history-row')).to_have_count(2)
    charts.get_by_role('button', name='Reset view', exact=True).click()
    expect(ranges.get_by_role('button', name='All time' if initial_window == 'all' else '90d', exact=True)).to_have_attribute('aria-pressed', 'true')
    page.wait_for_function("() => !Alpine.$data(document.querySelector('[data-listening-analytics]')).busy")
    restored = charts.evaluate('el => Alpine.$data(el).result')
    assert restored == original
    filters = charts.evaluate('el => Alpine.$data(el).filters()')
    assert filters['window'] == initial_window
    assert all(key not in filters for key in ('artist', 'genre', 'format', 'track', 'historyMetric'))
    expect(charts.get_by_label('Time grouping', exact=True)).to_have_value('auto')
    expect(charts.get_by_label('Listening measure', exact=True)).to_have_value('counts')
    assert f'window={initial_window}' in page.url


def test_old_filter_links_cannot_hide_listening_history(prepared_charts_app, page):
    url = prepared_charts_app + '/charts?view=analytics&window=7d'
    page.goto(url)
    charts = page.locator('[data-listening-analytics]')
    expect(charts.locator('.lp-summary')).to_be_visible()
    original = charts.evaluate('el => Alpine.$data(el).result')
    names = charts.locator('.lp-history-name').all_text_contents()
    assert original['total']['plays'] > 100 and len(names) > 1
    page.goto(url + '&artist=missing&genre=missing&format=missing&track=missing&historyMetric=sightings')
    expect(charts.locator('.lp-history-name')).to_have_text(names)
    assert charts.evaluate('el => Alpine.$data(el).result') == original
    assert charts.evaluate('el => Alpine.$data(el).result.historyMetric') == 'plays'
    page.get_by_role('group', name='Listening history window').get_by_role('button', name='30d', exact=True).click()
    assert all(field + '=' not in page.url for field in ('artist', 'genre', 'format', 'track', 'historyMetric'))
    page.go_back()
    expect(page.get_by_role('button', name='7d', exact=True)).to_have_attribute('aria-pressed', 'true')
    expect(charts.locator('.lp-history-name')).to_have_text(names)


@pytest.mark.parametrize('width',[1440])
def test_new_capture_shows_activity_without_claiming_discovery(live_app,store,page,width):
    store.settings.set_setting('listening_timezone','UTC')
    for index in range(100):
        key, video = f'new-{index}', f'new-video-{index}'
        seed_catalog_track(store,key,f'Song {index}',f'Artist {index}',video_id=video)
        store.history.record_play_event(1,key,video,NOW-(index%5)*86400)
    assert listening_analytics.build(store,NOW)
    page.set_viewport_size({'width':width,'height':1100})
    page.goto(live_app+'/charts?view=analytics&window=30d')
    charts=page.locator('[data-listening-analytics]')
    expect(charts.locator('.lp-summary')).to_be_visible()
    expect(charts.get_by_role('region',name='Artist listening histories',exact=True)).to_be_visible()
    expect(charts.get_by_role('region',name='Discovery listening',include_hidden=True)).to_be_hidden()
    assert charts.evaluate("el => Alpine.$data(el).result.total.plays") == 100
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


@pytest.mark.parametrize('width',[1440])
def test_daily_orbit_players_follow_their_arcs_without_overlapping_dates(live_app,store,page,width):
    store.settings.set_setting('listening_timezone','UTC')
    seed_catalog_track(store,'old','Earlier song','Returning artist',video_id='old-video')
    for ago in (110,108):
        store.history.record_play_event(1,'old','old-video',NOW-ago*86400)
    for ago in range(14):
        key,video=f'day-{ago}',f'daily-video-{ago}'
        seed_catalog_track(store,key,f'Song from {ago} days ago','Returning artist',video_id=video,
            thumbnail=f'/test-cover-{ago}.svg')
        store.history.record_play_event(1,key,video,NOW-ago*86400)
    assert listening_analytics.build(store,NOW)
    page.set_viewport_size({'width':width,'height':1100})
    plays = []
    page.on('request', lambda req: plays.append(req.post_data_json) if req.url.endswith('/play') else None)
    page.route('**/play',lambda route:route.fulfill(json={'ok':True}))
    page.route('**/test-cover-*.svg',lambda route:route.fulfill(content_type='image/svg+xml',
        body='<svg xmlns="http://www.w3.org/2000/svg" width="56" height="56"><rect width="56" height="56" fill="gold"/></svg>'))
    page.goto(live_app+'/charts')
    lead=page.locator('.le-lead')
    expect(lead.locator('h2')).to_have_text('Back to Returning artist.')
    players=lead.locator('.le-song-play')
    expect(lead.locator('.le-orbit-rib')).to_have_count(14 * 9)
    expect(lead.locator('.le-orbit-echo')).to_have_count(14 * 3)
    expect(players).to_have_count(14)
    expect(players.locator('img')).to_have_count(14)
    assert players.locator('img').evaluate_all('''images => images.every(image =>
        image.referrerPolicy==='no-referrer' && getComputedStyle(image).borderRadius==='0px')''')
    assert players.locator('.pl-play').evaluate_all("els => els.map(el => el.getAttribute('href'))")==[
        f'https://music.youtube.com/watch?v=daily-video-{ago}' for ago in reversed(range(14))]
    assert lead.locator('.le-composition > svg').evaluate('''svg => {
        const bounds=svg.viewBox.baseVal, center={x:bounds.width/2,y:bounds.height/2};
        const sleeves=[...svg.querySelectorAll('.le-song-sleeve')].map(el => el.getBBox());
        const dates=[...svg.querySelectorAll('.le-svg-date')].map(el => el.getBBox());
        const arcs=[...svg.querySelectorAll('.le-orbit-arc')];
        const overlaps=(a,b) => a.x<b.x+b.width && b.x<a.x+a.width && a.y<b.y+b.height && b.y<a.y+a.height;
        return sleeves.every((box,i) => {
            const point=arcs[i].getPointAtLength(arcs[i].getTotalLength()/2);
            const x=box.x+box.width/2-center.x, y=box.y+box.height/2-center.y;
            const ax=point.x-center.x, ay=point.y-center.y;
            return box.x>=0 && box.y>=0 && box.x+box.width<=bounds.width && box.y+box.height<=bounds.height
                && Math.abs(x*ay-y*ax)/Math.hypot(x,y)/Math.hypot(ax,ay)<.001
                && !dates.some(date => overlaps(box,date))
                && !sleeves.some((other,j) => i!==j && overlaps(box,other));
        });
    }''')
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    page.evaluate('document.fonts.ready')
    with page.expect_request('**/play') as playback:
        players.first.click()
    assert playback.value.post_data_json=={'url':'https://music.youtube.com/watch?v=daily-video-13'}
    assert len(page.context.pages)==1
    assert plays == [playback.value.post_data_json]


def test_editorial_covers_load_without_referrers_and_recover_from_broken_urls(live_app,store,page):
    from base64 import b64encode

    store.settings.set_setting('listening_timezone','UTC')
    for key,thumbnail in [('old','/editorial-cover.svg'),('new','/editorial-cover-missing.svg')]:
        seed_catalog_track(store,key,key.title(),'Artist',video_id='cover-'+key,thumbnail=thumbnail)
    for ago in (70,72):
        store.history.record_play_event(1,'old','cover-old',NOW-ago*86400)
    for key,ago,count in [('old',3,3),('new',2,2),('new',1,2)]:
        for index in range(count):
            store.history.record_play_event(1,key,'cover-'+key,NOW-ago*86400+index*3600)
    assert listening_analytics.build(store,NOW)
    requests=[]
    cover='<svg xmlns="http://www.w3.org/2000/svg" width="56" height="56"><rect width="56" height="56" fill="#ff0000"/></svg>'

    def respond(route):
        requests.append(route.request)
        if route.request.url.endswith('missing.svg') or 'referer' in route.request.headers:
            route.fulfill(status=404)
        else:
            route.fulfill(content_type='image/svg+xml',body=cover)

    page.route('**/editorial-cover*',respond)
    page.route('https://i.ytimg.com/vi/cover-*/hqdefault.jpg',respond)
    page.goto(live_app+'/charts')
    images=page.locator('.le-song-play img')
    expect(images).to_have_count(3)
    expect(images.nth(1)).to_have_attribute('src','https://i.ytimg.com/vi/cover-new/hqdefault.jpg')
    page.wait_for_function("[...document.querySelectorAll('.le-song-play img')].every(i=>i.complete && i.naturalWidth===56)")
    assert requests and all('referer' not in r.headers for r in requests)
    page.evaluate('document.fonts.ready')
    player=page.locator('.le-song-play').first
    page.mouse.move(0,0)
    raster='data:image/png;base64,'+b64encode(player.screenshot(animations='disabled')).decode()
    pixels=page.evaluate('''async source => {
        const image=new Image(); image.src=source; await image.decode();
        const canvas=document.createElement('canvas'); canvas.width=image.width; canvas.height=image.height;
        const context=canvas.getContext('2d'); context.drawImage(image,0,0);
        return {center:[...context.getImageData(Math.floor(image.width/2),Math.floor(image.height/2),1,1).data],
            corner:[...context.getImageData(2,2,1,1).data]};
    }''',raster)
    assert pixels['center'][:3]==[255,0,0]
    assert pixels['corner'][:3]==[255,0,0]
    expect(player.locator('.pl-play')).to_have_css('opacity','0')
    player.hover()
    expect(player.locator('.pl-play')).to_have_css('opacity','1')
    assert player.locator('img').evaluate("img=>getComputedStyle(img).borderRadius")=='0px'


def test_imported_sightings_have_their_own_history(live_app,store,page):
    seed_catalog_track(store,'import','Imported song','Imported artist',video_id='import-video',genre='Jazz')
    store.history.record_history_plays(1,NOW-86400,['import'],source_timezone='UTC')
    assert listening_analytics.build(store,NOW)
    page.goto(live_app + '/charts?view=analytics')
    charts = page.locator('[data-listening-analytics]')
    expect(charts.locator('.lp-history-name')).to_have_text('Imported artist')
    expect(charts.get_by_role('group',name='Listening history units')).to_have_count(0)
    expect(charts.locator('.lp-total-row')).to_contain_text('All history entries')
    expect(charts.locator('.lp-history-row strong')).to_have_text('1')
    expect(charts.locator('.lp-card:visible')).to_have_count(1)
    expect(charts.get_by_role('region',name='Artist listening histories',exact=True)).to_be_visible()
    assert charts.evaluate('el => Alpine.$data(el).result.historyMetric') == 'sightings'


@pytest.mark.parametrize('pending', ['preparing'])
def test_preparing_retry_and_empty_state(live_app,page,pending):
    state = {'ready':False}
    empty = {'schema':2,'today':'2026-10-24','built_at':NOW,'timezone':'UTC',
        'columns':['day','artist','genre','format',*listening_analytics.FIELDS,'track','artist_id'],'chunks':[]}

    def respond(route):
        if state['ready']:
            route.fulfill(json=empty)
        elif pending == 'preparing':
            route.fulfill(status=202, json={'status':'preparing'})
        else:
            route.fulfill(status=503, headers={'X-Read-Pending':'true', 'Retry-After':'1'})

    page.route('**/static/listening-analytics.js*', lambda route: (
        lambda resp: route.fulfill(
            response=resp,
            body=resp.body().replace(b'this.scheduleLoad(5000)', b'this.scheduleLoad(150)'),
        )
    )(route.fetch()))
    page.route('**/charts/listening-data', respond)
    page.goto(live_app + '/charts?view=analytics')
    charts = page.locator('[data-listening-analytics]')
    message = 'Preparing listening charts' if pending == 'preparing' else 'Loading listening history'
    expect(charts.get_by_role('status')).to_contain_text(message)
    state['ready'] = True
    expect(charts.locator('.lp-empty')).to_be_visible(timeout=10000)
    expect(charts.locator('.lp-summary')).to_contain_text('0 recorded plays')


@pytest.mark.parametrize('resource,failure,already_loaded', [
    ('manifest', 'http-503', False),
    ('manifest', 'connection-reset', True),
    ('chunk', 'http-503', False),
], ids=['manifest-503-initial', 'manifest-reset-refresh', 'chunk-503-initial'])
def test_listening_read_recovers_quietly(live_app, store, page, resource, failure, already_loaded):
    seed_catalog_track(store, 'recovery-track', 'Saved song', 'Local artist', video_id='recovery-video')
    store.history.record_play_event(1, 'recovery-track', 'recovery-video', NOW - 3600)
    assert listening_analytics.build(store, NOW)
    requests = []

    def fail_once(route):
        requests.append(route.request.url)
        if len(requests) != (2 if already_loaded else 1):
            route.continue_()
        elif failure == 'http-503':
            route.fulfill(status=503)
        else:
            route.abort('connectionreset')

    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.clock.install(time=NOW)
    # Keep the observation window open while Playwright waits for the read to settle.
    page.clock.pause_at(NOW + 60)
    path = '/charts/listening-chunk/' if resource == 'chunk' else '/charts/listening-data'
    page.route('**' + path + ('*' if resource == 'chunk' else ''), fail_once)
    charts = page.locator('[data-listening-analytics]')
    summary = charts.locator('.lp-summary')
    seven_days = page.get_by_role('group', name='Listening history window').get_by_role('button', name='7d', exact=True)
    url = live_app + '/charts?view=analytics&window=7d'

    def is_listening_read(request):
        return path in request.url

    if already_loaded:
        page.goto(url)
        expect(summary).to_contain_text('1 recorded plays')
        store.history.record_play_event(1, 'recovery-track', 'recovery-video', NOW - 1800)
        assert listening_analytics.build(store, NOW + 1)

    failed_read = (page.expect_response(is_listening_read) if failure == 'http-503'
                   else page.expect_event('requestfailed', predicate=is_listening_read))
    unavailable = 'chart' if resource == 'chunk' else 'data'
    with failed_read as failed, page.expect_event('console', predicate=lambda message:
            message.text.startswith(f'[Listening analytics] {unavailable} read unavailable')):
        if already_loaded:
            page.clock.fast_forward(120000)
        else:
            page.goto(url)
    failed_reads = 2 if already_loaded else 1
    if failure == 'http-503':
        assert failed.value.status == 503
    else:
        assert failed.value.failure == 'net::ERR_CONNECTION_RESET'
    page.clock.run_for(50)  # Deliver the status visibility update before the one-second retry.
    expect(charts).not_to_have_attribute('aria-busy', 'true')
    expect(charts.get_by_role('status')).not_to_be_visible()
    expect(charts.get_by_role('button', name='Try again', exact=True)).not_to_be_visible()
    expect(seven_days).to_have_attribute('aria-pressed', 'true')
    if already_loaded:
        expect(summary).to_contain_text('1 recorded plays')
    assert len(requests) == failed_reads
    with page.expect_response(is_listening_read) as retry:
        page.clock.fast_forward(950)
    assert retry.value.ok
    assert retry.value.url == failed.value.url
    expect(summary).to_contain_text('2 recorded plays' if already_loaded else '1 recorded plays')
    expect(charts).not_to_have_attribute('aria-busy', 'true')
    expect(seven_days).to_have_attribute('aria-pressed', 'true')
    expect(charts.locator('.lp-history-name')).to_have_text('Local artist')
    assert len(requests) == failed_reads + 1


@pytest.mark.parametrize('resource', ['manifest'])
def test_leaving_listening_analytics_cancels_read_retry(live_app, store, page, resource):
    seed_catalog_track(store, 'recovery-track', 'Saved song', 'Local artist', video_id='recovery-video')
    store.history.record_play_event(1, 'recovery-track', 'recovery-video', NOW - 3600)
    assert listening_analytics.build(store, NOW)
    requests = []

    def fail_once(route):
        requests.append(route.request.url)
        if len(requests) == 1:
            route.fulfill(status=503)
        else:
            route.continue_()

    page.clock.install()
    pattern = '**/charts/listening-chunk/*' if resource == 'chunk' else '**/charts/listening-data'
    page.route(pattern, fail_once)
    page.goto(live_app + '/charts?view=songs&window=7d')
    views = page.locator('.chart-views')
    analytics = views.get_by_role('button', name='Listening analytics', exact=True)
    with page.expect_response(pattern):
        analytics.click()
    charts = page.locator('[data-listening-analytics]')
    expect(charts).not_to_have_attribute('aria-busy', 'true')
    views.get_by_role('button', name='Top songs', exact=True).click()
    expect(charts).not_to_be_visible()
    page.clock.fast_forward(30000)
    assert len(requests) == 1
    analytics.click()
    expect(charts.locator('.lp-summary')).to_contain_text('1 recorded plays')
    expect(page.get_by_role('group', name='Listening history window').get_by_role('button', name='7d', exact=True)).to_have_attribute('aria-pressed', 'true')
    assert len(requests) == 2


def test_home_has_no_journal_and_hidden_charts_stories_do_not_count(prepared_charts_app,store,page,unlocked_home_controls):
    live_app = prepared_charts_app
    publish_menu(store,1)
    requests=[]
    impressions = []
    page.on('request', lambda req: impressions.extend(req.post_data_json['stories'])
            if req.url.endswith('/charts/listening-impressions') else None)
    page.on('request',lambda req: requests.append(req.url))
    page.clock.install()
    page.goto(live_app + '/#directions')
    expect(page.get_by_role('tab',name='Charts',exact=True)).to_have_count(0)
    expect(page.locator('[data-listening-edition]')).to_have_count(0)
    page.clock.fast_forward(1700)
    assert not any('/charts/listening-' in url for url in requests)
    page.goto(live_app+'/charts?view=songs')
    expect(page.locator('[data-listening-edition]')).to_have_count(0)
    page.clock.run_for(50)
    page.clock.fast_forward(1700)
    assert not any('/charts/listening-' in url for url in requests)
    page.locator('.chart-views').get_by_role('button',name='Home',exact=True).click()
    expect(page.locator('.le-lead')).to_be_visible()
    page.wait_for_function("""() => {
        const edition = document.querySelector('[data-listening-edition]');
        return edition && Alpine.$data(edition).timers.size > 0;
    }""")
    with page.expect_response('**/charts/listening-impressions') as exposure:
        page.clock.fast_forward(1800)
    assert exposure.value.ok
    order = page.locator('.le-story').evaluate_all('els => els.map(el => el.dataset.storyId)')
    assert impressions == [order[0]]
    assert any('/charts/listening-impressions' in url for url in requests)
    assert not any('/charts/listening-data' in url or '/charts/listening-chunk' in url for url in requests)
    # Switching tabs in place keeps the existing reading.
    tabs = page.locator('.chart-views')
    tabs.get_by_role('button', name='Top songs', exact=True).click()
    expect(page.locator('.le-lead')).to_be_hidden()
    tabs.get_by_role('button', name='Home', exact=True).click()
    expect(page.locator('.le-lead')).to_be_visible()
    page.clock.run_for(50)
    page.clock.fast_forward(1800)
    assert impressions == [order[0]]
    with page.expect_response('**/charts/listening-data', timeout=20_000) as manifest:
        page.locator('.chart-views').get_by_role('button',name='Listening analytics',exact=True).click()
    assert manifest.value.status == 200
    # The worker still has to load and aggregate the prepared chunks.
    expect(page.locator('.lp-summary')).to_be_visible(timeout=20_000)
    # History traversal fetches and mounts a fresh Charts page. Only a new
    # qualifying dwell on that page should send another impression.
    with page.expect_response('**/charts?view=home'):
        page.go_back()
    expect(page.locator('.le-lead')).to_be_visible()
    page.wait_for_function("""() => {
        const edition = document.querySelector('[data-listening-edition]');
        return edition && Alpine.$data(edition).timers.size > 0;
    }""")
    assert impressions == [order[0]]
    with page.expect_response('**/charts/listening-impressions') as exposure:
        page.clock.fast_forward(1800)
    assert exposure.value.ok
    page.clock.fast_forward(1800)
    assert page.locator('.le-story').evaluate_all('els => els.map(el => el.dataset.storyId)') == order
    assert impressions == [order[0], order[0]]


@pytest.mark.parametrize('first_result', ['delayed', 'http-error', 'network-error'])
def test_story_impression_across_tab_changes(prepared_charts_app, page, first_result):
    page.set_viewport_size({'width': 1440, 'height': 720})
    page.clock.install()
    page.goto(prepared_charts_app + '/charts?view=songs')
    expect(page.locator('[data-listening-edition]')).to_have_count(0)
    lead = page.locator('.le-lead')
    story = None
    tabs = page.locator('.chart-views')

    # Delay delivery to the page only after the real server has accepted the report.
    page.evaluate("""first => {
        const send = window.fetch;
        window.reports = [];
        window.fetch = async (url, options) => {
            if (url !== '/charts/listening-impressions') return send(url, options);
            reports.push(...JSON.parse(options.body).stories);
            if (reports.length > 1) return send(url, options);
            if (first === 'http-error') return new Response(null, {status: 503});
            if (first === 'network-error') throw new TypeError('Failed to fetch');
            const response = await send(url, options);
            await new Promise(resolve => window.releaseReport = resolve);
            return response;
        };
    }""", first_result)

    def read_lead():
        nonlocal story
        tabs.get_by_role('button', name='Home', exact=True).click()
        expect(lead).to_be_visible()
        if story is None:
            story = lead.get_attribute('data-story-id')
        page.wait_for_function("""id => {
            const edition = document.querySelector('[data-listening-edition]');
            return edition && Alpine.$data(edition).observer && Alpine.$data(edition).visible.has(id);
        }""", arg=story)
        page.clock.fast_forward(1800)

    def return_to_lead():
        tabs.get_by_role('button', name='Top songs', exact=True).click()
        expect(lead).to_be_hidden()
        read_lead()

    if first_result == 'delayed':
        with page.expect_response('**/charts/listening-impressions') as accepted:
            read_lead()
        assert accepted.value.status == 204
        page.wait_for_function('() => !!window.releaseReport')
        return_to_lead()
        assert page.evaluate('reports') == [story]
        page.evaluate('releaseReport()')
        expected = [story]
    else:
        read_lead()
        page.clock.fast_forward(1800)
        assert page.evaluate('reports') == [story]
        with page.expect_response('**/charts/listening-impressions') as retry:
            return_to_lead()
        assert retry.value.status == 204
        expected = [story, story]
    return_to_lead()
    assert page.evaluate('reports') == expected


def test_sparse_history_hides_charts_home_and_sightings_do_not_create_filler(live_app,store,page):
    seed_catalog_track(store,'sparse','One song','One artist',video_id='sparse-video')
    store.history.record_history_plays(1,NOW-86400,['sparse'],source_timezone='UTC')
    assert listening_analytics.build(store,NOW)
    store.settings.set_setting('last_sync_at','1')
    store.settings.set_setting('onboard_dismissed','1')
    page.goto(live_app + '/charts')
    expect(page.locator('.chart-views').get_by_role('button',name='Home',exact=True)).to_have_count(0)
    expect(page.locator('[data-listening-edition]')).to_have_count(0)


def test_confirmed_heart_without_playback_does_not_create_empty_charts(live_app,store,page):
    seed_catalog_track(store,'choice','A choice','One artist',video_id='choice-video')
    ratings.record_confirmed(store,1,'choice-video','LIKE',NOW-100)
    assert listening_analytics.build(store,NOW)
    page.goto(live_app+'/charts?view=home')
    feedback=page.get_by_role('region',name='Hearts and skulls',exact=True)
    expect(feedback).to_be_visible()
    expect(feedback.locator('.lp-feedback-chart')).not_to_be_visible()
    expect(feedback.locator('.lp-rating-row:visible')).to_have_count(1)
    expect(feedback.locator('.lp-rating-row:visible')).to_contain_text('Hearts given')
    page.locator('.chart-views').get_by_role('button',name='Listening analytics',exact=True).click()
    charts=page.locator('[data-listening-analytics]')
    expect(charts.locator('.lp-summary')).to_be_visible()
    expect(charts.locator('.lp-card:visible')).to_have_count(0)
    expect(charts.get_by_role('region',name='Hearts and skulls',exact=True)).to_have_count(0)


def test_long_explicit_daily_range_keeps_chart_resolution_without_detail_tables(live_app,store,page):
    from datetime import datetime,timezone
    seed_catalog_track(store,'long','A long history','One artist',video_id='long-video')
    for at in (datetime(2000,1,1,12,tzinfo=timezone.utc).timestamp(),NOW-100):
        store.history.record_play_event(1,'long','long-video',at)
    assert listening_analytics.build(store,NOW)
    errors=[]; page.on('pageerror',lambda error:errors.append(str(error)))
    page.goto(live_app+'/charts?view=analytics&window=all&period=day')
    charts=page.locator('[data-listening-analytics]')
    expect(charts.locator('.lp-summary')).to_be_visible(timeout=15000)
    assert charts.evaluate('el => Alpine.$data(el).result.period') == 'day'
    expect(charts.locator('table')).to_have_count(0)
    expect(charts.locator('.lp-total-bar')).to_have_count(2)
    expect(charts.locator('.lp-feedback-chart rect')).to_have_count(0)
    assert charts.evaluate('el => Alpine.$data(el).result.series.length') > 9000
    assert not errors,errors
