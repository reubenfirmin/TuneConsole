"""Music-group identity, composition and choice uncertainty stay distinct on small screens."""
from pathlib import Path
import json
import numpy as np
import pytest
from playwright.sync_api import expect

from tests.group_support import library
from tests.recommendation_support import seed_publication_subjects
from tests.test_mode_profiles import _groups
from yt_playlist.rec import embedding_vectors as embed
from yt_playlist.rec import choice_evidence


@pytest.mark.parametrize('width', [1440, 1024])
def test_music_groups_header_pins_below_navigation_while_scrolling(store, monkeypatch, request, page, width):
    from yt_playlist.rec import group_serving

    library(store)
    grouping = group_serving.view(store)
    template = grouping['groups'][0]
    grouping['groups'] = [{**template, 'group_id': f'group-{index}', 'name': f'Group {index}', 'size': 1}
                          for index in range(60)]
    grouping['counts'] = {'known': 60, 'unknown': 0}
    monkeypatch.setattr(group_serving, 'view', lambda _store: grouping)
    live_app = request.getfixturevalue('live_app')
    page.set_viewport_size({'width': width, 'height': 900})
    page.goto(live_app + '/taste#groups')
    table = page.get_by_role('table', name='Music groups')
    expect(table.locator('tbody tr')).to_have_count(60)
    page.evaluate("async () => { await document.fonts.ready; await Promise.all(document.querySelector('main').getAnimations().map(animation => animation.finished)); }")
    heading = table.get_by_role('columnheader', name='Group', exact=True)
    for distance in (180, 480):
        table.evaluate("(table, distance) => window.scrollTo({top: table.getBoundingClientRect().top + scrollY + distance, behavior: 'instant'})", distance)
        geometry = heading.evaluate("""header => {
            const nav = document.querySelector('.topbar');
            const setup = document.querySelector('.setup-banner');
            const setupBottom = setup ? Math.max(0, setup.getBoundingClientRect().bottom) : 0;
            const expected = Math.max(setupBottom, getComputedStyle(nav).position === 'fixed' ? 0 : nav.getBoundingClientRect().bottom);
            return {actual: header.getBoundingClientRect().top, expected,
                configured: getComputedStyle(header).top, navHeight: nav.offsetHeight};
        }""")
        page.screenshot(path=str(Path(request.config.getoption('output')) / f'music-groups-pinned-{width}-{distance}.png'))
        assert abs(geometry['actual'] - geometry['expected']) <= 1, geometry
    page.screenshot(path=str(Path(request.config.getoption('output')) / f'music-groups-pinned-{width}.png'))


def test_music_groups_show_counts_and_keep_search_and_sort_on_refresh(store, request, page):
    library(store, jazz=48)
    # Display eligibility belongs to listening-layer modeling, not the
    # Library population represented by this chart and table.
    with store.conn:
        store.conn.execute("UPDATE taste_groups SET current_definition="
                           "json_set(current_definition, '$.display', json('false'))")
        store.conn.execute("""INSERT INTO taste_groups(external_key, created_at, current_definition)
            SELECT 'empty-group', 0, json_set(current_definition, '$.name', 'Music like Empty')
            FROM taste_groups LIMIT 1""")
    seed_publication_subjects(store, [{'key': 'unmatched|artist', 'video_id': 'unmatched',
        'title': 'Unmatched song', 'artist': 'Artist', 'genre': 'House'}])
    live_app = request.getfixturevalue('live_app')
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(live_app + '/taste#groups')

    table = page.get_by_role('table', name='Music groups')
    rows = table.locator('tbody tr')
    expect(rows).to_have_count(2)
    expect(table).not_to_contain_text('Music like Empty')
    expect(page.locator('.taste-group-metrics div').filter(has_text='Groups')).to_contain_text('2')
    expect(page.locator('.taste-groups-head .section-note')).to_have_text(
        'Your collection is organized into groups using artist, genre, and audio attributes. '
        'These are used to produce mixes and radio sessions.')
    chart = page.locator('#taste-groups-panel .taste-library-styles')
    expect(chart.get_by_role('heading', name='Music groups in your library')).to_be_visible()
    expect(chart.get_by_role('img')).to_have_count(2)
    assert sorted(chart.get_by_role('img').evaluate_all("parts => parts.map(part => parseFloat(part.style.width))")) == [40, 60]
    assert chart.bounding_box()['y'] < table.bounding_box()['y']
    expect(page.locator('.taste-group-metrics div').filter(has_text='Tracks grouped')).to_contain_text('80')
    expect(page.locator('.taste-group-metrics dt')).to_have_text(['Groups', 'Tracks grouped', 'Tracks awaiting a match'])
    expect(page.locator('.taste-group-metrics div').filter(has_text='Tracks awaiting a match')).to_contain_text('1')
    expect(page.locator('.taste-group-progress')).to_have_count(0)
    expect(page.locator('#taste-groups-panel')).not_to_contain_text(
        'Tracks awaiting a match can still appear in Fresh and On Air while enrichment continues.')
    expect(page.locator('.taste-group-metrics')).not_to_contain_text('queued')
    expect(rows.first).to_have_attribute('data-size', '48')
    bars = rows.locator('.taste-share-track i')
    assert [bar.evaluate('bar => bar.style.width') for bar in bars.all()] == ['100%', '66.6667%']

    table.get_by_role('button', name='Tracks').press('Enter')
    expect(table.get_by_role('columnheader', name='Tracks')).to_have_attribute('aria-sort', 'ascending')
    expect(rows.first).to_have_attribute('data-size', '32')
    table.get_by_role('button', name='Group', exact=True).click()
    expect(rows.first.locator('strong')).to_contain_text('House', ignore_case=True)

    search = page.get_by_role('searchbox', name='Find a group or artist')
    search.fill('jazz')
    expect(rows.filter(visible=True)).to_have_count(1)
    expect(rows.filter(visible=True).first.locator('strong')).to_contain_text('Jazz', ignore_case=True)
    before_refresh = table.element_handle()
    with page.expect_response(lambda response: response.url.endswith('/taste/grouping-preview')) as refresh:
        page.evaluate("htmx.ajax('GET', '/taste/grouping-preview', {target: '#taste-grouping-preview-body'})")
    assert refresh.value.ok
    page.wait_for_function('table => !table.isConnected', arg=before_refresh)
    expect(search).to_have_value('jazz')
    expect(table.get_by_role('columnheader', name='Group')).to_have_attribute('aria-sort', 'ascending')
    expect(rows.filter(visible=True)).to_have_count(1)
    search.fill('no music group matches this')
    expect(page.get_by_text('No groups match your search.')).to_be_visible()
    search.clear()
    expect(rows.filter(visible=True)).to_have_count(2)
    for width in (1440, 1024):
        page.set_viewport_size({'width': width, 'height': 900})
        page.evaluate('window.scrollTo(0, 0)')
        page.screenshot(path=str(Path(request.config.getoption('output')) / f'music-groups-table-{width}.png'), full_page=True)
    page.get_by_role('tab', name='Taste profile', exact=True).click()
    expect(page.locator('#taste-profile-panel .taste-liked-map')).to_be_visible()
    expect(page.locator('#taste-profile-panel .taste-library-styles')).to_have_count(0)
    expect(page.locator('#taste-profile-panel')).not_to_contain_text(
        'Explore music groups to see broad groups, smaller interests, representative artists and mix availability.')
    assert errors == []


@pytest.mark.parametrize('width', [1440, 1024])
def test_library_group_chart_keeps_all_groups_visible(store, monkeypatch, request, page, width):
    from yt_playlist.rec import group_serving

    library(store)
    grouping = group_serving.view(store)
    template = grouping['groups'][0]
    grouping['groups'] = [
        {**template, 'group_id': f'group-{index}', 'name': f'Area {index + 1}',
         'size': max(1, int(500 / (index + 1) ** .72)), 'display': False}
        for index in range(359)]
    grouping['counts'] = {'known': sum(group['size'] for group in grouping['groups']), 'unknown': 0}
    monkeypatch.setattr(group_serving, 'view', lambda _store: grouping)
    live_app = request.getfixturevalue('live_app')
    page.set_viewport_size({'width': width, 'height': 900})
    page.goto(live_app + '/taste#groups')
    chart = page.locator('#taste-groups-panel .taste-library-styles')
    expect(chart.get_by_role('heading', name='Music groups in your library')).to_be_visible()
    segments = chart.locator('.layer-ribbon .seg')
    expect(segments).to_have_count(359)
    assert segments.last.get_attribute('aria-label').startswith('Area 359, 0.')
    ribbon = chart.locator('.layer-ribbon').bounding_box()
    last = segments.last.bounding_box()
    assert last['width'] > 0
    assert last['x'] + last['width'] <= ribbon['x'] + ribbon['width'] + 1
    chart.screenshot(path=str(Path(request.config.getoption('output')) / f'music-groups-all-{width}.png'))


def test_choice_totals_survive_a_changed_group_publication(store, request, page):
    library(store, jazz=48)
    # The shared browser app's clock is fixed at 1.0.
    now = -100
    for format in ('mixes', 'radio'):
        option = ({'id': 'old-option', 'intent': 'wheelhouse', 'label': 'Jazz for the evening',
                   'genres': ['Jazz']} if format == 'mixes' else
                  {'id': 'old-option', 'intent': 'seed',
                   'tracks': [{'video_id': 'radio-song', 'genre': 'House'}]})
        oid = choice_evidence.issue(store, format, [option],
            now, context={'at': now}, opportunity_id=f'past-{format}')
        choice_evidence.respond(store, oid, 'choice', now + 1, option_id='old-option')
        if format == 'radio':
            choice_evidence.respond(store, oid, 'start', now + 2, option_id='old-option',
                                    details={'video_id': 'radio-song'})
    switch = choice_evidence.issue(store, 'radio', [
        {'id': 'house', 'intent': 'direction', 'active': True,
         'tracks': [{'video_id': 'radio-song', 'genre': 'House'}]},
        {'id': 'jazz', 'intent': 'direction', 'active': False,
         'tracks': [{'video_id': 'next-song', 'genre': 'Jazz'}]}],
        now + 3, context={}, episode_id='past-radio', opportunity_id='past-switch')
    choice_evidence.respond(store, switch, 'choice', now + 4, option_id='jazz')
    choice_evidence.respond(store, switch, 'start', now + 5, option_id='jazz',
                            details={'video_id': 'next-song'})
    choice_evidence.compile_report(store, now + 6)
    state = store.rec_proposals.get_proposals('group_choice_bandit')
    assert state['picked'] == 3
    store.rec_proposals.put_proposals('group_choice_bandit', {**state, 'generation': 'older-publication'}, now + 6)

    live_app = request.getfixturevalue('live_app')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/taste#overview')
    expect(page.locator('#taste-overview-panel').get_by_role('heading', name='Your Library by genre')).to_be_visible()
    expect(page.locator('#taste-overview-panel').get_by_role('heading', name='Your music groups', exact=True)).to_have_count(0)
    expect(page.locator('#taste-overview-panel')).not_to_contain_text('The genres at the heart of your library.')
    summary = page.locator('#taste-overview-panel .taste-choice-summary')
    expect(summary.get_by_role('heading', name='Mix Tapes picked')).to_be_visible()
    expect(summary.locator('.taste-choice-caption').first).to_have_text('Share of 1 recorded pick')
    expect(summary.get_by_role('list', name='Mix Tape selections by type')).to_contain_text('Wheelhouse')
    expect(summary.get_by_role('list', name='Mix Tape selections by type')).to_contain_text('100%')
    expect(summary.get_by_role('list', name='Most selected Mix Tape genres')).to_contain_text('jazz')
    expect(summary.get_by_role('img', name='50 percent of On Air selections changed streams')).to_be_visible()
    expect(summary.locator('.taste-choice-radio-totals')).to_contain_text('Tracks played2')
    expect(summary.locator('.taste-choice-radio-totals')).to_contain_text('Stream change1')
    expect(summary.get_by_role('heading', name='Stream changes by genre')).to_be_visible()
    examples = summary.get_by_role('list', name='Recent On Air genre transitions')
    expect(examples).to_contain_text('House')
    expect(examples).to_contain_text('Jazz')
    expect(examples.locator('.taste-share-track')).to_have_count(0)
    expect(summary).not_to_contain_text('No genre pair has repeated')
    tiles = summary.get_by_role('list', name='Mix Tape selections by type').locator('li')
    expect(tiles).to_have_count(4)
    assert tiles.evaluate_all('nodes => { const b = nodes.map(n => n.getBoundingClientRect()); return b[0].y === b[1].y && b[2].y === b[3].y && b[2].y > b[0].y; }')
    expect(summary).not_to_contain_text('Still learning')
    expect(page.locator('#taste-overview-panel .taste-status-line')).to_have_count(0)
    expect(page.locator('#taste-overview-panel')).not_to_contain_text('Model ready')
    summary.scroll_into_view_if_needed()
    page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'recorded-choice-totals.png'), full_page=True)
    page.set_viewport_size({'width': 1024, 'height': 900})
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    summary.scroll_into_view_if_needed()
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'recorded-choice-totals-1024.png'), full_page=True)


def test_repeated_stream_transitions_show_distinct_frequencies(store, request, page):
    pairs = [('House', 'Jazz')] * 3 + [('Rock', 'Pop')] * 2 + [('Techno', 'Funk')]
    for index, (source, destination) in enumerate(pairs):
        opportunity = choice_evidence.issue(store, 'radio', [
            {'id': 'current', 'intent': 'direction', 'active': True,
             'tracks': [{'video_id': f'current-{index}', 'genre': source}]},
            {'id': 'chosen', 'intent': 'direction', 'active': False,
             'tracks': [{'video_id': f'chosen-{index}', 'genre': destination}]},
        ], -100 + index * 2, context={}, episode_id=f'radio-{index}',
            opportunity_id=f'switch-{index}')
        choice_evidence.respond(store, opportunity, 'choice', -99 + index * 2, option_id='chosen')
    assert [row['count'] for row in choice_evidence.compile_report(store, 1)['patterns']['radio']['transitions']] == [3, 2, 1]

    live_app = request.getfixturevalue('live_app')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/taste#overview')
    summary = page.locator('#taste-overview-panel .taste-choice-summary')
    expect(summary.get_by_role('heading', name='Repeated changes', exact=True)).to_be_visible()
    repeated = summary.get_by_role('list', name='Repeated On Air genre transitions')
    expect(repeated.locator('li')).to_have_count(2)
    expect(repeated.locator('li').first).to_contain_text('House')
    expect(repeated.locator('li').first).to_contain_text('Jazz')
    expect(repeated.locator('li').first.locator('b')).to_have_text('3')
    expect(repeated.locator('li').nth(1)).to_contain_text('Rock')
    expect(repeated.locator('li').nth(1)).to_contain_text('Pop')
    expect(repeated.locator('li').nth(1).locator('b')).to_have_text('2')
    expect(repeated).not_to_contain_text('Techno')
    widths = repeated.locator('.taste-share-track i').evaluate_all(
        '(nodes) => nodes.map(node => parseFloat(node.style.width))')
    assert widths[0] == 100 and 66 < widths[1] < 67
    summary.screenshot(path=str(Path(request.config.getoption('output')) / 'repeated-stream-transitions.png'))
    page.set_viewport_size({'width': 1024, 'height': 900})
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    summary.screenshot(path=str(Path(request.config.getoption('output')) / 'repeated-stream-transitions-1024.png'))


def test_stream_genre_choices_show_recurring_sides_of_unique_pairs(store, request, page):
    pairs = [('House', 'Jazz'), ('Techno', 'Jazz'), ('House', 'Pop'),
             ('House', 'Funk'), ('Rock', 'Jazz'), ('Ambient', 'Disco')]
    for index, (source, destination) in enumerate(pairs):
        opportunity = choice_evidence.issue(store, 'radio', [
            {'id': 'current', 'intent': 'direction', 'active': True, 'tracks': [{'genre': source}]},
            {'id': 'chosen', 'intent': 'direction', 'tracks': [{'genre': destination}]}],
            -100 + index * 2, context={}, opportunity_id=f'unique-switch-{index}')
        choice_evidence.respond(store, opportunity, 'choice', -99 + index * 2, option_id='chosen')
    choice_evidence.compile_report(store, 1)
    live_app = request.getfixturevalue('live_app')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/taste#overview')
    summary = page.locator('#taste-overview-panel .taste-choice-summary')
    left = summary.get_by_role('list', name='Genres changed from')
    chosen = summary.get_by_role('list', name='Genres changed to')
    expect(left).to_contain_text('House3')
    expect(chosen).to_contain_text('Jazz3')
    expect(summary.get_by_role('heading', name='Repeated changes', exact=True)).to_have_count(0)
    recent = summary.get_by_role('list', name='Recent On Air genre transitions')
    expect(recent.locator('li').first).to_have_text('AmbienttoDisco')
    expect(recent.locator('.taste-share-track')).to_have_count(0)
    for width in (1440, 1024):
        page.set_viewport_size({'width': width, 'height': 1000})
        summary.screenshot(path=str(Path(request.config.getoption('output')) / f'stream-genre-directions-{width}.png'))
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


@pytest.mark.parametrize("width", [1440, 1024])
def test_mix_groups_explain_composition_and_choice_uncertainty(live_app, store, page, width, request):
    _groups(store)
    keys = []
    vector = np.eye(5, dtype=np.float32)[2]
    for i in range(12):
        tid = store.tracks.upsert_track(f"techno-{i}", f"Techno track {i}", "Artist", None, None)
        store.tracks.set_track_genre(tid, "Techno")
        store.tracks.set_track_year(tid, 2015)
        keys.append(f"techno track {i}|artist")
    modes = store.modes.list_modes()
    modes.append({"mode_id": 3, "label": "techno", "families": [["techno", 12]],
                  "size": 12, "centroid": vector, "rep_keys": keys[:3],
                  "space": embed.content_space_id(store)})
    store.modes.replace_modes(modes, [], 1)
    store.rec_model.replace_rec_content_vectors(store.rec_model.get_rec_content_vectors() + [(k, vector.tobytes()) for k in keys])
    for epoch in range(61):
        store.modes.log_impressions(epoch, [("fresh", 3)], 1)
    for pid in range(22):
        store.modes.log_pick(pid, 3, 1)
    store.modes.log_impressions(62, [("fresh", 1)], 1)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": width, "height": 1000})
    page.goto(live_app + "/taste#generated")
    section = page.locator('[aria-labelledby="generation-learning-title"]')
    expect(section.get_by_role("table", name="Music groups and mix choices")).to_be_visible()
    rows = section.locator(".choice-chart-row")
    expect(rows).to_have_count(3)
    # Untried groups have no score, even though the sampler's unused prior is 50/100.
    expect(rows.locator(".choice-group-head > strong")).to_have_text([
        "Techno · 2010s", "2010s Blend", "House · 2020s"])
    expect(section.locator('.choice-period')).to_have_text('Older mix records · Last 90 days · 3 groups')
    expect(section.get_by_role('columnheader')).to_have_text([
        'Music group', 'Choice score\n0\n50\n100', 'Mixes included', 'Mixes created'], use_inner_text=True)
    evidence = [{detail['l']: detail['v'] for detail in json.loads(row.get_attribute('data-tip'))['rows']}
                for row in rows.all()]
    assert evidence[0]['Estimated range'] == '29–44'
    assert evidence[0]['Mixes included'] == '61' and evidence[0]['Mixes created'] == '22'
    assert evidence[1]['House'] == '40%' and evidence[2]['House'] == '100%'
    # Position the chart before hover; an unfinished smooth scroll dismisses
    # the tooltip and moves its source away from the stationary pointer.
    rows.nth(0).evaluate("row => row.scrollIntoView({block: 'center', behavior: 'instant'})")
    rows.nth(0).hover()
    tip = page.locator('.viz-tip.on')
    expect(tip).to_contain_text('Estimated range29–44')
    expect(tip).to_be_visible()
    expect(tip).to_have_css('opacity', '1')
    page.screenshot(path=str(Path(request.config.getoption('output')) /
                             f'taste-choice-pointer-tooltip-{width}.png'))
    # Park the pointer off the chart before exercising keyboard navigation.
    page.mouse.move(0, 0)
    expect(tip).to_have_count(0)
    rows.nth(0).locator('.choice-estimate').focus()
    expect(tip).to_contain_text('Estimated range29–44')
    expect(tip).to_be_visible()
    expect(tip).to_have_css('opacity', '1')
    page.keyboard.press('Tab')
    expect(tip).to_contain_text('House40%')
    expect(tip).to_be_visible()
    expect(tip).to_have_css('opacity', '1')
    page.screenshot(path=str(Path(request.config.getoption('output')) /
                             f'taste-choice-keyboard-tooltip-{width}.png'))
    expect(rows.nth(2).locator(".choice-dot, .choice-band")).to_have_count(0)
    expect(rows.nth(2)).to_contain_text("Untried")
    expect(section.locator('.choice-reading-key, .choice-interval, .generation-calculation, details, input')).to_have_count(0)
    section.get_by_text('Mixes included', exact=True).hover()
    expect(tip).to_contain_text('Inclusion does not confirm that you saw the mix')
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    if width >= 1040:
        main = page.locator("main.page-taste").bounding_box()
        assert abs(main["x"] + main["width"] - width) < 1
    for row in rows.all():
        bounds = row.bounding_box()
        assert bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= width
        centers = row.evaluate("""el => Array.from(el.querySelectorAll(
            '.choice-style, .choice-range, .choice-band, .choice-dot, .choice-estimate > .mono, .choice-count'
        ), item => { const r = item.getBoundingClientRect(); return r.y + r.height / 2; })""")
        assert max(centers) - min(centers) < 1
    page.get_by_role('tab', name='Listening choices', exact=True).focus()
    page.mouse.move(0, 0)
    expect(tip).to_have_count(0)
    page.screenshot(path=str(Path(request.config.getoption('output')) / f'taste-groups-{width}.png'), full_page=True)

    page.get_by_role('tab', name='Overview', exact=True).click()
    choices = page.locator('#taste-overview-panel .taste-choice-summary')
    expect(choices.get_by_role('heading', name='Your mix preferences')).to_be_visible()
    expect(choices).not_to_contain_text('There isn’t a clear preference to compare yet')
    expect(choices).not_to_contain_text('Techno · 2010s')

    for epoch in range(63, 123):
        store.modes.log_impressions(epoch, [('fresh', 1)], 1)
    page.reload()
    expect(choices.get_by_role('heading', name='Your mix preferences')).to_be_visible()
    expect(choices).not_to_contain_text('Techno · 2010s')
    choices.scroll_into_view_if_needed()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.screenshot(path=str(Path(request.config.getoption('output')) / f'taste-choice-overview-{width}.png'))
    assert errors == []


def test_current_choice_chart_distinguishes_seen_music_and_response_evidence(store, request, page):
    from yt_playlist.rec import group_viz, taste_display

    library(store)
    groups = group_viz.prepared(store)['groups']
    selected, seen = groups[:2]
    for group, name in zip((selected, seen), (
            'alternative rock (Glass Beams)', 'trance (Orkidea & LTN)')):
        with store.conn:
            store.conn.execute("UPDATE taste_groups SET current_definition="
                               "json_set(current_definition, '$.name', ?) WHERE external_key=?",
                               (name, group['group_id']))
        group['name'] = name
    live_app = request.getfixturevalue('live_app')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    pending = []
    page.route('**/taste/panels/generated', lambda route: pending.append(route))
    page.goto(live_app + '/taste#overview')
    with page.expect_request('**/taste/panels/generated'):
        page.get_by_role('tab', name='Listening choices', exact=True).click()
    expect(page.locator('#taste-generated-panel [data-taste-loading]')).to_have_text('Loading listening choices…')
    assert len(pending) == 1
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'taste-current-choices-loading.png'), full_page=True)
    pending.pop().continue_()
    page.unroute('**/taste/panels/generated')
    section = page.locator('[aria-labelledby="generation-learning-title"]')
    expect(section.locator('.taste-quiet')).to_have_text('Your choices will appear here after you see or select mixes on Home.')
    expect(section.locator('.choice-chart')).to_have_count(0)
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'taste-current-choices-empty.png'), full_page=True)

    for group, option, at in ((selected, 'selected', -60), (seen, 'seen', -30)):
        oid = choice_evidence.issue(store, 'mixes', [
            {'id': option, 'group_id': group['group_id'], 'label': group['name'], 'genres': ['House']}],
            at, context={'at': at}, opportunity_id=option)
        choice_evidence.respond(store, oid, 'visible', at + 1, visible=[option])
        if option == 'selected':
            # A later response to the same option is still one selected option.
            choice_evidence.respond(store, oid, 'choice', at + 2, option_id=option)
            choice_evidence.respond(store, oid, 'choice', at + 3, option_id=option)
    choice_evidence.compile_report(store, 1.)
    page.reload()
    expect(section.locator('.choice-period')).to_have_text('Last 90 days · 2 groups')
    chosen_row = section.locator(f'[data-group="{selected["group_id"]}"]')
    seen_row = section.locator(f'[data-group="{seen["group_id"]}"]')
    for row, name in ((chosen_row, 'Alternative Rock (Glass Beams)'),
                      (seen_row, 'Trance (Orkidea & LTN)')):
        expect(row.locator('.choice-group-head > strong')).to_have_text(name)
        assert json.loads(row.get_attribute('data-tip'))['title'] == name
        assert row.locator('.choice-estimate').get_attribute('aria-label').startswith(name + '.')
    overview = taste_display.overview({'families': {}},
        modes=[{'mode_id': 0, 'label': selected['name'], 'size': 1}], shares={0: 1},
        n=1, current_modes=True, coverage={}, changes=[])
    assert overview['recent']['shifts'][0]['label'] == chosen_row.locator('.choice-group-head > strong').inner_text()
    expect(chosen_row.locator('.choice-dot')).to_have_count(1)
    expect(chosen_row.locator('.choice-offers, .choice-selections')).to_have_text(['1', '1'])
    expect(seen_row.locator('.choice-waiting')).to_have_text('No responses yet')
    expect(seen_row.locator('.choice-dot, .choice-band, .mono')).to_have_count(0)
    expect(seen_row.locator('.choice-offers, .choice-selections')).to_have_text(['1', '0'])
    chosen_row.locator('.choice-estimate').focus()
    tip = page.locator('.viz-tip.on')
    expect(tip).to_contain_text('Days with responses1')
    page.context.grant_permissions(['clipboard-read', 'clipboard-write'])
    tip.get_by_role('button', name='Copy', exact=True).click()
    copied = page.evaluate('navigator.clipboard.readText()')
    assert 'Alternative Rock (Glass Beams)' in copied
    assert 'Offers: 1\nSelections: 1\nDays with responses: 1' in copied
    seen_row.hover()
    expect(tip).to_contain_text('No responses yet')
    expect(tip).to_contain_text('Days with responses0')
    page.mouse.move(0, 0)
    section.get_by_text('Offers', exact=True).focus()
    expect(tip).to_contain_text('counted once per option')
    expect(tip).to_contain_text('group counts overlap')
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'taste-current-choices-offers-definition.png'), full_page=True)
    for width in (1440, 1024, 1920):
        page.set_viewport_size({'width': width, 'height': 1000})
        page.get_by_role('tab', name='Listening choices', exact=True).focus()
        page.mouse.move(0, 0)
        expect(tip).to_have_count(0)
        section.screenshot(path=str(Path(request.config.getoption('output')) / f'taste-current-choices-{width}.png'))
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_choice_names_match_saved_preferences_through_overview(store, request, page):
    from yt_playlist.rec import group_viz

    library(store)
    groups = group_viz.prepared(store)['groups'][:2]
    examples = [
        ('electronic / alternative rock', 'Electronic / Alternative Rock'),
        ('dance (Jacob Tillberg & R3set)', 'Dance (Jacob Tillberg & R3set)'),
    ]
    for index, (group, (stored, _displayed)) in enumerate(zip(groups, examples)):
        with store.conn:
            store.conn.execute("UPDATE taste_groups SET current_definition="
                               "json_set(current_definition, '$.name', ?) WHERE external_key=?",
                               (stored, group['group_id']))
        option = f'formatted-{index}'
        opportunity = choice_evidence.issue(store, 'mixes', [
            {'id': option, 'group_id': group['group_id'], 'label': stored, 'genres': ['House']}],
            -60, context={'at': -60}, opportunity_id=option)
        choice_evidence.respond(store, opportunity, 'choice', -59, option_id=option)
        factor = 1.05 if index == 0 else .9
        store.rec_signals.log_graduation(f'group:{group["group_id"]}',
                                        'dated-support', 2, factor, factor, 1.)
    choice_evidence.compile_report(store, 1.)
    live_app = request.getfixturevalue('live_app')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/taste')
    page.get_by_role('tab', name='Overview', exact=True).click()
    names = page.locator('.taste-recent-summary .taste-preference-name')
    expect(names).to_have_text([displayed for _stored, displayed in reversed(examples)])
    page.screenshot(path=str(Path(request.config.getoption('output')) /
                             'taste-choice-formatted-saved-preferences.png'), full_page=True)
    page.get_by_role('tab', name='Listening choices', exact=True).click()
    section = page.locator('[aria-labelledby="generation-learning-title"]')
    for group, (_stored, displayed) in zip(groups, examples):
        row = section.locator(f'[data-group="{group["group_id"]}"]')
        expect(row.locator('.choice-group-head > strong')).to_have_text(displayed)
        assert row.locator('.choice-estimate').get_attribute('aria-label').startswith(displayed + '.')
        row.scroll_into_view_if_needed()
        row.locator('.choice-estimate').focus()
        tip = page.locator('.viz-tip.on')
        expect(tip).to_be_visible()
        expect(tip).to_contain_text(displayed)
    page.screenshot(path=str(Path(request.config.getoption('output')) /
                             'taste-choice-formatted-chart-details.png'))
