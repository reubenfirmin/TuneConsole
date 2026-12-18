"""Taste overview, playlist influence, recommendation comparison and feedback."""
import re
import json
from pathlib import Path
from tests.conftest import seed_catalog_track
from tests.derived_rating_support import seed_dislike, seed_like
from tests.group_support import publish_keyed
from tests.retained_rating_support import observe_rating
from tests.liked_heatmap_support import (
    hover_canvas_pair, canvas_pair_color, position_card_below_header, assert_card_unobstructed,
    assert_comparison_readable,
)
from urllib.parse import urlsplit

import numpy as np
import pytest
from playwright.sync_api import expect
from tests.browser.playback_socket import mock_playback

from yt_playlist.rec import rec_params
from yt_playlist.repos import recording_neighbor_edges
from yt_playlist.util.matching import identity_key
from yt_playlist.util.navigation import track_url


def test_related_artist_settings_save_and_reset(live_app, store, page, request):
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/taste#settings/features')
    page.get_by_role('tab', name='Related artists', exact=True).click()
    expect(page.locator('#param-artist_provider_scale')).to_be_visible()
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'related-artist-settings.png'))
    for name in ('artist_content_weight', 'artist_edge_weight', 'artist_youtube_weight', 'artist_provider_scale'):
        slider = page.locator(f'#param-{name}')
        expect(slider).to_be_visible()
        spec = rec_params.PARAMS_BY_NAME[name]
        with page.expect_response(lambda response: response.url.endswith('/taste/param') and response.ok):
            slider.press('ArrowRight')
        assert rec_params.get_param(store, name) == pytest.approx(spec.default + spec.step)
        with page.expect_response(lambda response: response.url.endswith('/taste/reset-param') and response.ok):
            page.locator(f'button[data-target="param-{name}"]').click()
        assert rec_params.get_param(store, name) == spec.default
    expect(page.locator('#out-param-artist_provider_scale')).to_have_text('65%')


def test_profile_explains_the_four_listening_layers(store, page, request):
    rec_params.set_param(store, 'now_min_events', 4)
    rec_params.set_param(store, 'session_halflife_h', 2.5)
    rec_params.set_param(store, 'play_halflife_d', 13)
    account = store.accounts.upsert_account('main', None, True)
    groups = []
    for genre, character in [('Jazz', .1), ('Techno', .9)]:
        keys = [f'{genre.lower()} {index}|artist {index}' for index in range(8)]
        for index, key in enumerate(keys):
            seed_catalog_track(store, key, f'{genre} {index}', f'Artist {index}',
                               video_id=f'{genre.lower()}-{index}', genre=genre)
        groups.append((genre, keys, character))
    publish_keyed(store, groups)
    store.rec_model.set_weight('genre:jazz', 1.5, now=1)

    live_app = request.getfixturevalue('live_app')
    panels = []
    page.on('request', lambda request: panels.append(urlsplit(request.url).path)
            if '/taste/panels/' in request.url else None)
    page.set_viewport_size({'width': 1440, 'height': 960})
    page.goto(live_app + '/taste#profile')

    explanation = page.get_by_role('region', name='How recommendation layers work')
    heading = explanation.get_by_role('heading', name='How recommendation layers work')
    expect(heading).to_be_visible()
    expect(explanation.locator('.taste-layer-card').get_by_role('heading', level=3)).to_have_text(
        ['NOW', 'TODAY', 'RECENT', 'PERMANENT'])
    current = explanation.get_by_role('region', name='NOW', exact=True)
    expect(current).to_contain_text('30 minutes of inactivity')
    expect(current).to_contain_text('No active listening yet.')
    expect(current).to_contain_text('at least 4 distinct tracks')
    expect(current).to_contain_text('choose music groups')
    today = explanation.get_by_role('region', name='TODAY', exact=True)
    expect(today).to_contain_text('halves every 2.5 hours')
    expect(today).to_contain_text('No listening recorded today.')
    expect(today.get_by_text('Average play weight remaining')).to_have_count(0)
    recent = explanation.get_by_role('region', name='RECENT', exact=True)
    activity = recent.get_by_role('combobox', name='Activity')
    expect(recent).to_contain_text('13 days')
    expect(recent).to_contain_text('No recent plays.')
    activity.press('ArrowDown')
    expect(recent.get_by_text('No recent likes.')).to_be_visible()
    permanent = explanation.get_by_role('region', name='PERMANENT', exact=True)
    expect(permanent).to_contain_text('Carries saved preferences')
    expect(explanation.locator('.taste-library-styles .seg')).to_have_count(0)
    expect(explanation).not_to_contain_text('0/0')
    assert panels == ['/taste/panels/profile']
    output = Path(request.config.getoption('output'))
    page.set_viewport_size({'width': 1440, 'height': 1350})
    heading.scroll_into_view_if_needed()
    explanation.screenshot(path=output / 'taste-layers-quiet.png')

    page.set_viewport_size({'width': 800, 'height': 900})
    expect(heading).to_be_visible()
    assert explanation.evaluate('(el) => el.scrollWidth <= el.clientWidth + 1')
    explanation.get_by_role('link', name='Recent & learning').click()
    expect(page.get_by_role('heading', name='Recent sound')).to_be_visible()
    assert panels == ['/taste/panels/profile', '/taste/panels/learning']
    profile_tab = page.get_by_role('tab', name='Taste profile')
    profile_tab.click()
    explanation.get_by_role('link', name='Settings').click()
    expect(page.get_by_role('tab', name='Main controls')).to_be_visible()
    assert panels == ['/taste/panels/profile', '/taste/panels/learning', '/taste/panels/settings']
    profile_tab.click()
    expect(heading).to_be_visible()

    for index, key in enumerate(groups[0][1][:3] + groups[1][1][:1]):
        video_id = key.split('|')[0].replace(' ', '-')
        store.history.record_play_event(account, key, video_id, -86400. + index, source_timezone='UTC')
        store.history.record_play_event(account, key, video_id, (index + 1) / 10, source_timezone='UTC')

    page.reload()
    expect(current).to_contain_text('4 eligible matches for group recommendations (4 required).')
    expect(today).to_contain_text('0 of 4 eligible matches.')
    for reading in (current, today):
        expect(reading).to_contain_text('4 distinct tracks matched.')
        expect(reading.locator('.layer-ribbon .seg')).to_have_count(2)
    for reading in (current, today):
        picker = reading.get_by_role('combobox', name='Music group')
        details = reading.locator('.taste-layer-detail:visible')
        expect(details).to_contain_text('3 tracks · 75%')
        picker.press('ArrowDown')
        expect(details).to_contain_text('1 track · 25%')
    expect(today.locator('.taste-layer-detail:visible')).to_contain_text('Average play weight remaining')
    expect(recent.locator('.taste-layer-detail:visible')).to_contain_text('4 recent events')
    expect(recent.locator('.taste-layer-detail:visible')).to_contain_text('Weight halves every 13 days')

    genre = explanation.get_by_role('combobox', name='Compare by genre')
    factors = explanation.locator('.taste-layer-factors:visible')
    genre.select_option(label='jazz')
    expect(factors).to_contain_text('1.50×')
    genre.select_option(index=1 if genre.input_value() == '0' else 0)
    expect(factors).not_to_contain_text('1.50×')
    explanation.get_by_role('link', name='See the full genre chart').press('Enter')
    expect(page.get_by_role('region', name='Genre portrait')).to_be_focused()
    assert urlsplit(page.url).fragment == 'profile'

    for width, name in ((1440, 'desktop'), (800, 'narrow-desktop')):
        page.set_viewport_size({'width': width, 'height': 1750})
        explanation.evaluate("(el) => el.scrollIntoView({block: 'center'})")
        explanation.screenshot(path=output / f'taste-layers-{name}.png')


def test_profile_compares_genres_and_likeness_groups_with_coverage(store, page, request):
    store.accounts.upsert_account('main', None, True)
    groups = []
    for genre, character in (('Jazz', .1), ('Electronic', .9)):
        keys = [f'{genre.lower()} {index}|artist {index}' for index in range(8)]
        for index, key in enumerate(keys):
            seed_catalog_track(store, key, f'{genre} {index}', f'Artist {index}',
                               video_id=f'{genre.lower()}-{index}', genre=genre)
        groups.append((genre, keys, character))
    publish_keyed(store, groups)
    left, right = [store.conn.execute('SELECT id FROM recordings WHERE identity_key=?', (key,)).fetchone()[0]
                   for key in ('jazz 0|artist 0', 'electronic 0|artist 0')]
    with store.conn:
        recording_neighbor_edges.update_pairs(store.conn, put=[
            (min(left, right), max(left, right), .75, .8, bytes(32), 1)])
    for key, genre in (('unknown|artist', 'Unmapped fixture tag'),
                       ('cleared|artist', 'Techno'), ('unrated|artist', 'House')):
        title = key.split('|')[0]
        seed_catalog_track(store, key, title, 'Artist', video_id=title, genre=genre)
    observe_rating(store, 'jazz 0|artist 0', 'LIKE', 1)
    observe_rating(store, 'electronic 0|artist 0', 'LIKE', 1)
    observe_rating(store, 'unknown|artist', 'LIKE', 1)
    observe_rating(store, 'cleared|artist', 'LIKE', 1)
    observe_rating(store, 'cleared|artist', 'INDIFFERENT', 2)
    assert {row[0] for row in store.conn.execute("SELECT item_key FROM rec_feedback WHERE kind='like'")} == {
        'jazz 0|artist 0', 'electronic 0|artist 0', 'unknown|artist'}

    live_app = request.getfixturevalue('live_app')
    page.set_viewport_size({'width': 1440, 'height': 960})
    page.goto(live_app + '/taste#overview')
    overview = page.locator('.taste-summary').first
    expect(overview.get_by_role('heading', name='Your Library by genre')).to_be_visible()
    expect(overview).to_contain_text('Each song counts once, plus once for each day you listened to it.')
    expect(overview).to_contain_text('Electronic & Synth')
    expect(overview).not_to_contain_text(re.compile('electro-synth', re.I))
    for width in (1440, 1024):
        page.set_viewport_size({'width': width, 'height': 960})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        overview.screenshot(path=Path(request.config.getoption('output')) / f'library-genres-{width}.png')
    overview.get_by_role('link', name='See genres in your liked songs').click()
    visual = page.locator('.taste-liked-map')
    expect(visual).to_be_visible()
    expect(visual.get_by_role('heading', name='The shape of your likes', exact=True)).to_be_visible()
    expect(visual.get_by_role('heading', name='Genre families', exact=True)).to_be_visible()
    expect(visual.get_by_text('Your liked songs by genre and music group.', exact=True)).to_have_count(0)
    expect(visual.get_by_role('heading', name='Music groups', exact=True)).to_be_visible()
    expect(visual.get_by_text('Music groups bring together similar songs.', exact=True)).to_have_count(0)
    expect(visual.locator('.taste-liked-genre .taste-liked-coverage-label')).to_have_text(
        '2 of 3 liked songs have a known genre family.')
    expect(visual.locator('.taste-liked-group .taste-liked-coverage-label')).to_have_text(
        '2 of 3 likes · 2 groups')
    expect(visual.locator('.taste-liked-genre .taste-liked-bar-label')).to_have_text(['Electronic & Synth', 'Jazz'])
    expect(page.locator('.taste-profile')).not_to_contain_text(re.compile('electro-synth', re.I))
    expect(visual.locator('.taste-liked-group .taste-liked-bars, .taste-liked-tail, .taste-liked-heatmap-note')).to_have_count(0)
    heatmap = visual.locator('.taste-liked-heatmap-canvas')
    expect(heatmap).to_have_attribute('data-layout-ready', 'true')
    expect(heatmap).to_have_attribute('data-group-count', '2')
    expect(heatmap.locator('*')).to_have_count(0)
    group_ids = json.loads(heatmap.get_attribute('data-group-ids'))
    hover_canvas_pair(page, heatmap, *group_ids)
    expect(visual.locator('.taste-liked-heatmap-reading')).to_have_text('Resemblance: 75%')
    heatmap.focus()
    heatmap.press('ArrowLeft')
    expect(visual.locator('.taste-liked-heatmap-reading')).to_have_text('Same music group')
    graph = json.loads(visual.locator('[data-taste-liked-heatmap]').text_content())
    jazz_id = next(node['id'] for node in graph['nodes'] if node['name'] == 'Jazz')
    hover_canvas_pair(page, heatmap, jazz_id, jazz_id)
    expect(visual.locator('.taste-liked-heatmap-selected > strong')).to_have_text('Jazz')
    expect(visual.get_by_role('button', name='Zoom in', exact=True)).to_be_disabled()
    expect(visual.locator('.taste-liked-relations')).to_have_count(0)
    expect(visual.locator('.taste-liked-pair-chart, .taste-liked-pair-key')).to_have_count(0)
    expect(visual).not_to_contain_text(re.compile('pair coverage|possible pairs?|music areas|evidence-weighted resemblance|clusters|connected graph', re.I))
    for width in (1440, 1024):
        page.set_viewport_size({'width': width, 'height': 960})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        assert visual.locator('.taste-liked-heatmap-layout').evaluate('''el => {
          const panel = el.parentElement, style = getComputedStyle(panel);
          const available = panel.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
          return Math.abs(el.getBoundingClientRect().width - available) < 1;
        }''')
        visual.screenshot(path=Path(request.config.getoption('output')) / f'liked-landscape-{width}.png')
    influence = page.locator('#taste-playlist-influence')
    influence.scroll_into_view_if_needed()
    expect(page.get_by_text('Loading taste influences…', exact=True)).to_have_count(0)
    page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
    page.screenshot(path=Path(request.config.getoption('output')) / 'taste-profile-1440.png', full_page=True)
    page.set_viewport_size({'width': 1024, 'height': 900})
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
    page.screenshot(path=Path(request.config.getoption('output')) / 'taste-profile-1024.png', full_page=True)


def test_profile_liked_landscape_keeps_all_groups_in_a_compact_card(store, page, request, monkeypatch):
    from yt_playlist.rec import taste_analysis

    rows = [('jazz' if index < 30 else 'techno' if index < 37 else None,
             index, f'Region {index}', 5 if index < 10 else 1)
            for index in range(127)]
    rows[0] = ('jazz', 0, 'Wide WWWWWW music group with a long name', 5)
    rows[1] = ('jazz', 1, 'Instrumental indie & alternative rock / classic rock', 5)
    links = [(index, index + 1, .9 - index * .025, .8) for index in range(0, 20, 2)]
    links += [(0, index, .8 - index * .001, .8) for index in range(3, 127, 2)]
    landscape = taste_analysis.liked_landscape(rows, family_labels={'jazz': 'Jazz', 'techno': 'Techno'})
    graph_data = taste_analysis.liked_group_graph(landscape,
        [(row[1], row[2]) for row in rows], links)
    monkeypatch.setattr(taste_analysis, 'liked_landscape', lambda *args, **kwargs: landscape)
    monkeypatch.setattr(taste_analysis, 'liked_group_graph', lambda *args: graph_data)
    mock_playback(page, {
        'connected': True, 'now_playing': {
            'video_id': 'saved-song', 'title': 'Saved song', 'artist': 'Saved artist',
            'paused': True, 'source': {'kind': 'playlist', 'title': 'Saved playlist',
                                     'url': '/playlists/1'},
        },
    })
    live_app = request.getfixturevalue('live_app')
    page.set_viewport_size({'width': 1024, 'height': 960})
    page.goto(live_app + '/taste#profile')
    visual = page.locator('.taste-liked-map')
    expect(visual.locator('.taste-liked-pair-chart, .taste-liked-pair-key')).to_have_count(0)
    expect(visual.locator('.taste-liked-score-bars, .taste-liked-tail')).to_have_count(0)
    expect(visual.locator('.taste-liked-group .taste-liked-coverage-label')).to_contain_text(
        '127 groups')
    heatmap = visual.locator('.taste-liked-heatmap-canvas')
    expect(heatmap).to_have_attribute('data-layout-ready', 'true')
    expect(heatmap).to_have_attribute('data-group-count', '127')
    expect(heatmap.locator('*')).to_have_count(0)
    hover_canvas_pair(page, heatmap, 0, 2)
    expect(visual.locator('.taste-liked-heatmap-reading')).to_have_text('No comparison recorded')
    hover_canvas_pair(page, heatmap, 0, 1)
    expect(visual.locator('.taste-liked-heatmap-reading')).to_have_text('Resemblance: 90%')
    for _ in range(5):
        visual.get_by_role('button', name='Zoom in', exact=True).click()
    expect(heatmap).to_have_attribute('data-visible-groups', '4')
    expect(visual.get_by_role('button', name='Zoom in', exact=True)).to_be_disabled()
    expect(visual.locator('.taste-liked-heatmap-selected > strong')).to_have_text(
        'Wide WWWWWW music group with a long name')
    expect(visual.locator('.taste-liked-comparisons')).to_contain_text(
        'Instrumental indie & alternative rock / classic rock')
    visual.locator('.taste-liked-heatmap-layout').screenshot(
        path=Path(request.config.getoption('output')) / 'liked-heatmap-full-labels.png')
    # Arrow navigation brings an off-screen area into view without dropping it.
    heatmap.focus()
    for _ in range(12):
        heatmap.press('ArrowDown')
    first_row = heatmap.get_attribute('data-first-row')
    box = heatmap.bounding_box()
    page.mouse.move(box['x'] + box['width'] * .75, box['y'] + box['height'] * .75)
    page.mouse.down()
    page.mouse.move(box['x'] + box['width'] * .5, box['y'] + box['height'] * .5, steps=4)
    page.mouse.up()
    expect(heatmap).not_to_have_attribute('data-first-row', first_row)
    visual.screenshot(path=Path(request.config.getoption('output')) / 'liked-heatmap-zoomed.png')
    visual.get_by_role('button', name='Show all', exact=True).click()
    expect(heatmap).to_have_attribute('data-visible-groups', '127')
    expect(heatmap.locator('*')).to_have_count(0)
    visual.screenshot(path=Path(request.config.getoption('output')) / 'liked-landscape-many-groups.png')
    expect(visual.locator('.taste-liked-group .taste-liked-coverage-label')).to_contain_text('167 of 167')
    hover_canvas_pair(page, heatmap, 99, 99)
    expect(visual.locator('.taste-liked-heatmap-selected > strong')).to_have_text('Region 99')
    panel = visual.locator('.taste-liked-group')
    player = page.locator('.global-now-playing')
    expect(player).to_be_visible()
    for width, height in ((1024, 768), (1440, 900), (1920, 1080)):
        page.set_viewport_size({'width': width, 'height': height})
        hover_canvas_pair(page, heatmap, 0, 1)
        position_card_below_header(panel)
        comparisons = visual.locator('.taste-liked-comparisons')
        comparisons.evaluate('el => el.scrollTop = 0')
        assert_comparison_readable(comparisons.get_by_role('button').first)
        page.screenshot(path=Path(request.config.getoption('output')) / f'liked-groups-card-{width}.png')
        assert panel.bounding_box()['height'] < height
        assert panel.evaluate('el => el.scrollHeight <= el.clientHeight + 1'), {
            'viewport': (width, height), 'card': panel.bounding_box(),
            'detail': visual.locator('.taste-liked-heatmap-detail').bounding_box(),
            'overflow': panel.evaluate('el => [el.scrollHeight, el.clientHeight]'),
        }
        assert_card_unobstructed(panel)
        last = comparisons.get_by_role('button').last
        last.scroll_into_view_if_needed()
        last.click()
        expect(last).to_have_attribute('aria-pressed', 'true')
        position_card_below_header(panel)
        assert_comparison_readable(last)
        assert_card_unobstructed(panel)
        page.screenshot(path=Path(request.config.getoption('output')) / f'liked-groups-last-related-{width}.png')


def test_liked_heatmap_ranks_supported_comparisons_and_keeps_scores_unchanged(store, page, request, monkeypatch):
    from yt_playlist.rec import taste_analysis

    names = ['Selected music group', 'Thin evidence', 'Strong evidence', 'Almost identical but barely measured']
    rows = [(None, index + 1, name, 3) for index, name in enumerate(names)]
    links = [(1, 2, .9, .01), (1, 3, .9, .8), (1, 4, .99, .001)]
    landscape = taste_analysis.liked_landscape(rows, family_labels={})
    graph = taste_analysis.liked_group_graph(landscape, [(row[1], row[2]) for row in rows], links)
    monkeypatch.setattr(taste_analysis, 'liked_landscape', lambda *args, **kwargs: landscape)
    monkeypatch.setattr(taste_analysis, 'liked_group_graph', lambda *args: graph)
    live_app = request.getfixturevalue('live_app')
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(live_app + '/taste#profile')
    visual = page.locator('.taste-liked-map')
    canvas = visual.locator('.taste-liked-heatmap-canvas')
    expect(canvas).to_have_attribute('data-layout-ready', 'true')
    comparisons = visual.locator('.taste-liked-comparisons')
    expect(comparisons.locator('.taste-liked-comparison-name')).to_have_text([names[2], names[1], names[3]])
    expect(comparisons.locator('strong')).to_have_text(['90%', '90%', '99%'])
    strengths = comparisons.locator('.taste-liked-comparison-bar i').evaluate_all(
        'items => items.map(el => Number(getComputedStyle(el).opacity))')
    assert strengths[0] > strengths[1] > strengths[2]
    hover_canvas_pair(page, canvas, 1, 2)
    weak_color = canvas_pair_color(canvas, 1, 2)
    hover_canvas_pair(page, canvas, 1, 3)
    strong_color = canvas_pair_color(canvas, 1, 3)
    assert strong_color != weak_color
    # Stronger evidence remains visible in gray; an individual comparison does
    # not turn orange simply because its own resemblance/support are high.
    assert strong_color[2] >= strong_color[0]
    expect(visual.locator('.taste-liked-heatmap-reading')).to_have_text('Resemblance: 90%')
    # Keyboard users can choose a readable comparison without aiming at a cell.
    choice = comparisons.get_by_role('button').last
    choice.focus()
    choice.press('Enter')
    expect(choice).to_have_attribute('aria-pressed', 'true')
    expect(visual.locator('.taste-liked-heatmap-comparison > strong')).to_have_text(names[3])
    expect(visual.locator('.taste-liked-heatmap-reading')).to_have_text('Resemblance: 99%')
    ordered = json.loads(canvas.get_attribute('data-group-ids'))
    assert abs(ordered.index(1) - ordered.index(3)) == 1
    assert errors == []


@pytest.mark.parametrize('likes', [0, 1])
def test_liked_heatmap_handles_no_likes_and_a_single_group(store, page, request, likes):
    store.accounts.upsert_account('main', None, True)
    keys = [f'jazz {index}|artist' for index in range(8)]
    for index, key in enumerate(keys):
        seed_catalog_track(store, key, f'Jazz {index}', 'Artist', video_id=f'jazz-{index}')
    publish_keyed(store, [('Jazz', keys, .1)])
    if likes:
        observe_rating(store, keys[0], 'LIKE', 1)
    live_app = request.getfixturevalue('live_app')
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(live_app + '/taste#profile')
    visual = page.locator('.taste-liked-map')
    expect(visual).to_be_visible()
    canvas = visual.locator('.taste-liked-heatmap-canvas')
    if likes:
        expect(canvas).to_have_attribute('data-group-count', '1')
        expect(visual.locator('.taste-liked-heatmap-selected > strong')).to_have_text('Jazz')
        expect(visual.get_by_text('No comparisons recorded for this group yet.', exact=True)).to_be_visible()
        expect(visual.get_by_role('button', name='Zoom in', exact=True)).to_be_disabled()
        canvas.press('ArrowRight')
        expect(visual.locator('.taste-liked-heatmap-reading')).to_have_text('Same music group')
    else:
        expect(canvas).to_have_count(0)
    assert errors == []


def test_liked_heatmap_keeps_zero_resemblance_distinct_from_missing_comparisons(store, page, request, monkeypatch):
    from yt_playlist.rec import taste_analysis

    rows = [(None, index, f'Area {index}', 2) for index in (1, 2, 3)]
    landscape = taste_analysis.liked_landscape(rows, family_labels={})
    graph_data = taste_analysis.liked_group_graph(landscape,
        [(row[1], row[2]) for row in rows] + [(4, 'Unliked bridge')], [(1, 2, 0, .8)])
    monkeypatch.setattr(taste_analysis, 'liked_landscape', lambda *args, **kwargs: landscape)
    monkeypatch.setattr(taste_analysis, 'liked_group_graph', lambda *args: graph_data)
    live_app = request.getfixturevalue('live_app')
    page.goto(live_app + '/taste#profile')
    visual = page.locator('.taste-liked-map')
    heatmap = visual.locator('.taste-liked-heatmap-canvas')
    expect(heatmap).to_have_attribute('data-group-count', '3')
    hover_canvas_pair(page, heatmap, 1, 2)
    expect(visual.locator('.taste-liked-heatmap-reading')).to_have_text('Resemblance: 0%')
    measured_fill = canvas_pair_color(heatmap, 1, 2)
    hover_canvas_pair(page, heatmap, 1, 3)
    expect(visual.locator('.taste-liked-heatmap-reading')).to_have_text('No comparison recorded')
    assert canvas_pair_color(heatmap, 1, 3) != measured_fill
    expect(visual.locator('.taste-liked-heatmap-detail')).not_to_contain_text('Unliked bridge')


@pytest.mark.parametrize("width", [1440])
def test_preview_and_compare_named_profiles_and_play_tracks(live_app, store, page, monkeypatch, width, request):
    from yt_playlist.rec import surfaces
    from tests.test_score_trace import _model

    title = 'A song with a "long" title & another verse'
    _model(store, album='Comparison album', thumbnail='/static/nag/intro.webp')
    store.rec_model.set_weight('genre:techno', 2.0, now=1)
    trace = {"durable": .4, "transient_delta": .1, "session_delta": 0,
             "audio_delta": 0, "axes": {}, "contexts": [{"name": "Night drive"}]}
    sample = [surfaces.ForYouItem(title, "Artist & guest", "An album", "preview-song",
                                  "/static/nag/intro.webp", 0, "In your taste neighbourhood",
                                  key="song|artist", lane="neighbourhood", trace=trace),
              surfaces.ForYouItem("Missing artwork", "Another artist", "", "missing-art",
                                  "/static/missing-art.jpg", 0, "A deep cut",
                                  key="missing|artist", lane="deep_cut"),
              surfaces.ForYouItem("Unresolved song", "Unknown artist", "", None,
                                  None, 0, "Playlist neighbor", key="unknown|artist", lane="rotation")]
    monkeypatch.setattr(surfaces, "taste_sample", lambda *a, **kw: sample)
    play_requests = []
    page.route("**/play", lambda route: (play_requests.append(route.request.post_data_json),
                                        route.fulfill(json={"ok": True})))
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": width, "height": 1000})
    page.goto(live_app + "/taste#experiment")
    form = page.locator('#taste-experiment-profiles > form')

    def capture(name):
        expect(form.locator('input')).to_have_count(1)
        form.get_by_label('New starting point').fill(name)
        form.get_by_role('button', name='Save starting point', exact=True).click()
        expect(page.get_by_role('heading', name=name, exact=True)).to_be_visible()

    def open_preference_controls():
        page.get_by_role('tab', name='Settings', exact=True).click()
        page.get_by_role('tab', name='By feature', exact=True).click()
        page.get_by_role('tab', name='Ranking & feedback', exact=True).click()

    def open_learning_controls():
        page.get_by_role('tab', name='Settings', exact=True).click()
        page.get_by_role('tablist', name='Settings sections', exact=True).get_by_role(
            'tab', name='Learning', exact=True).click()
        page.get_by_role('tab', name='Recent influence', exact=True).click()

    def change_setting(name, value):
        slider = page.locator(f'#param-{name}')
        expect(slider).to_be_visible()
        with page.expect_response(lambda response: response.url.endswith('/taste/param') and response.ok):
            slider.evaluate('''(el, value) => {
                el.value = value;
                el.dispatchEvent(new Event('input'));
                el.dispatchEvent(new Event('change'));
            }''', value)

    capture('Initial settings')
    open_preference_controls()
    with page.expect_response(lambda r: r.url.endswith('/taste/experiment-profiles') and r.request.method == 'GET' and r.ok):
        change_setting('axis_weight_cap', '2')
    open_learning_controls()
    with page.expect_response(lambda r: r.url.endswith('/taste/experiment-profiles') and r.request.method == 'GET' and r.ok):
        change_setting('facet_gain', '0.55')
    page.get_by_role('tab', name='Experiment', exact=True).click()
    expect(form).to_be_visible()
    capture('Higher preferences')
    initial = page.locator('.taste-experiment-profile').filter(has=page.get_by_role('heading', name='Initial settings'))
    expect(initial.get_by_text('Preference strength')).to_be_visible()
    expect(initial.get_by_text('Recent genre, era, and artist influence')).to_be_visible()
    initial.locator('.taste-experiment-profile-head').hover()
    expect(initial.locator('input[type=number]')).to_have_count(0)
    rename = initial.get_by_role('textbox', name='Rename Initial settings')
    expect(rename).to_be_visible()
    rename.fill('First capture')
    with page.expect_response(lambda r: r.url.endswith('/taste/experiment-profiles/selection') and r.ok):
        rename.press('Enter')
    expect(page.get_by_role('heading', name='First capture', exact=True)).to_be_visible()
    page.screenshot(path=Path(request.config.getoption('output')) / f'taste-profiles-inline-rename-{width}.png')

    page.get_by_role('tab', name='Preview & compare').click()
    expect(page.get_by_role('checkbox', name='First capture')).to_be_visible()
    expect(page.get_by_role('checkbox', name='Current settings')).to_have_count(0)
    page.get_by_role('button', name='Compare profiles').click()
    settings = page.get_by_role('table', name='Parameter differences')
    expect(settings.get_by_role('columnheader')).to_have_text(['Setting', 'Current settings', 'First capture'])
    expect(settings.locator('tbody td')).to_have_text(['2', '1.4', '0.55', '0.35'])
    page.get_by_role('checkbox', name='Higher preferences').check()
    with page.expect_response(lambda response: response.url.endswith('/experiment-profiles/compare')) as second:
        page.get_by_role('button', name='Compare profiles').click()
    assert second.value.ok
    assert second.value.text().count('<th scope="col">Higher preferences</th>') >= 2
    initial_result = page.get_by_role('region', name='Result for First capture', exact=True)
    expect(initial_result.get_by_role('button', name='Use First capture as current settings')).to_be_visible()
    expect(page.get_by_role('region', name='Result for Higher preferences', exact=True)).to_contain_text('Comparison baseline')
    page.get_by_role('heading', name='Comparison results', exact=True).scroll_into_view_if_needed()
    page.screenshot(path=Path(request.config.getoption('output')) / f'taste-profiles-summary-{width}.png')
    ranking = page.get_by_role('table', name='Song ranking by profile')
    expect(ranking.locator(':scope > thead th')).to_have_text(
        ['Song', 'Higher preferences', 'First capture'])
    held = ranking.locator('td[data-outcome="score"]').first
    # Same explicit genre preference, no listener evidence distinguishing A4 and A5.
    runner_up = 'A5'
    expect(held).to_contain_text('Preference strength lowered its score.')
    expect(held).to_contain_text(f'It stayed ahead of {runner_up}.')
    expect(held).not_to_contain_text('Recent genre, era, and artist influence')
    factors = ranking.locator('details').first
    factors.locator(':scope > summary').click()
    expect(factors.get_by_text('Applied preference factor')).to_be_visible()
    expect(page.get_by_role('heading', name=re.compile('^Changed results'))).to_be_visible()
    expect(factors.get_by_text('This song was ranked using listener evidence and your controls.').first).to_be_visible()
    allocation = factors.locator('.taste-experiment-allocation').first
    expect(allocation.locator('p').first).not_to_be_visible()
    expect(factors.get_by_text(f'It stayed ahead of {runner_up} in Taste matches (both scored 0.3243, so category order broke the tie).')).to_be_visible()
    unchanged = factors.locator('.taste-experiment-unchanged-factors')
    expect(unchanged.get_by_role('table')).not_to_be_visible()
    unchanged.locator('summary').click()
    expect(unchanged.get_by_role('table')).to_be_visible()
    unchanged.locator('summary').click()
    assert rec_params.get_param(store, 'axis_weight_cap') == 2
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    factors.scroll_into_view_if_needed()
    page.screenshot(path=Path(request.config.getoption('output')) / f'taste-profiles-details-{width}.png')
    allocation.locator('summary').click()
    expect(allocation).to_contain_text('Each pick lowers a category')
    allocation.screenshot(path=Path(request.config.getoption('output')) / f'taste-profiles-allocation-{width}.png')
    allocation.locator('summary').click()

    page.get_by_text('Sample current suggestions').click()
    page.get_by_role('button', name='Refresh sample', exact=True).click()
    sample_table = page.get_by_role("table", name="Sample suggestions", exact=True)
    expect(sample_table.get_by_role("row")).to_have_count(4)
    expect(sample_table.locator(".taste-track-art img")).to_have_count(1)
    expect(sample_table.get_by_text("Playback unavailable", exact=True)).to_be_visible()
    play = sample_table.get_by_role("link", name=f"Play {title} by Artist & guest on YouTube Music", exact=True)
    assert play.bounding_box()["width"] >= 44
    play.focus()
    with page.expect_response(lambda response: urlsplit(response.url).path == "/play"):
        play.press("Enter")
    assert play_requests == [{"url": "https://music.youtube.com/watch?v=preview-song"}]
    expect(sample_table.get_by_role("link", name=title, exact=True)).to_have_attribute("href", track_url(sample[0]))
    assert page.url.endswith("#experiment/preview")
    assert len(page.context.pages) == 1
    expect(page.locator(".sample-note")).to_contain_text("Sample updated")

    page.get_by_role('button', name='Use First capture as current settings').click()
    previous_content = page.locator('#app-page').element_handle()
    with page.expect_response(lambda response: urlsplit(response.url).path.endswith('/apply')) as applied:
        page.get_by_role('dialog', name='Confirm').get_by_role('button', name='Confirm').click()
    assert applied.value.ok and applied.value.headers['hx-refresh'] == 'true'
    previous_content.wait_for_element_state('hidden')
    expect(page.get_by_role('heading', name='Preview & compare')).to_be_visible()
    open_preference_controls()
    expect(page.locator('#param-axis_weight_cap')).to_have_value('1.4')
    open_learning_controls()
    expect(page.locator('#param-facet_gain')).to_have_value('0.35')
    page.get_by_role('tab', name='Experiment', exact=True).click()
    page.get_by_role('checkbox', name='Higher preferences').check()
    page.get_by_role('button', name='Compare profiles').click()
    expect(settings.get_by_role('columnheader')).to_have_text(['Setting', 'First capture', 'Higher preferences'])
    expect(settings.locator('tbody tr').filter(has_text='Preference strength').get_by_role('cell')).to_have_text(
        ['1.4', '2'])
    page.get_by_role('button', name='Remove Higher preferences').click()
    page.get_by_role('dialog', name='Confirm').get_by_role('button', name='Confirm').click()
    expect(page.get_by_role('checkbox', name='First capture')).to_be_visible()
    expect(page.get_by_role('checkbox', name='Higher preferences')).to_have_count(0)
    assert rec_params.get_param(store, 'axis_weight_cap') == 1.4
    assert errors == []


@pytest.mark.parametrize('width', [1440])
def test_experiment_comparison_makes_no_effect_clear(live_app, store, page, width, request):
    from tests.test_score_trace import _model
    from yt_playlist.controllers.taste_experiments import TasteExperiments

    _model(store, album='Comparison album', thumbnail='/static/nag/intro.webp')
    rec_params.set_param(store, 'axis_weight_cap', 1.4)
    TasteExperiments(store.settings, store.rec_model).save('Lower preference limit')
    rec_params.set_param(store, 'axis_weight_cap', 2)
    page.set_viewport_size({'width': width, 'height': 1000})
    page.goto(live_app + '/taste#experiment/preview')
    page.get_by_role('button', name='Compare profiles').click()
    result = page.get_by_role('region', name='Result for Lower preference limit', exact=True)
    expect(result).to_contain_text(re.compile(r'Same \d+ songs, same order\.'))
    expect(result).to_contain_text('Scores unchanged.')
    expect(result.get_by_role('button', name='Use Lower preference limit as current settings')).to_be_visible()
    expect(result.get_by_role('button', name='Remove Lower preference limit')).to_be_visible()
    expect(page.get_by_role('table', name='Song ranking by profile', exact=True)).to_have_count(0)
    held = page.locator('.taste-experiment-held')
    expect(held.get_by_role('table', name='Unchanged song ranking by profile', exact=True)).not_to_be_visible()
    page.get_by_role('heading', name='Comparison results', exact=True).scroll_into_view_if_needed()
    page.screenshot(path=Path(request.config.getoption('output')) / f'taste-profiles-no-effect-{width}.png')
    held.locator(':scope > summary').click()
    table = held.get_by_role('table', name='Unchanged song ranking by profile', exact=True)
    expect(table).to_be_visible()
    expect(table.get_by_role('link', name='A6', exact=True)).to_be_visible()
    factors = table.locator('.taste-experiment-factors', has_text='Ranking details for A6')
    factors.locator(':scope > summary').click()
    expect(factors.get_by_role('table', name='Changed factors for A6')).to_contain_text('Preference cap')
    expect(factors.get_by_role('table', name=re.compile('Unchanged factors'))).not_to_be_visible()
    factors.locator('.taste-experiment-unchanged-factors > summary').click()
    expect(factors.get_by_role('table', name=re.compile('Unchanged factors'))).to_be_visible()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_overview_updates_itself_when_background_genre_repair_finishes(store, page, monkeypatch, request):
    from yt_playlist.rec.rec_worker import RecWorker
    repairing = {"busy": True}
    monkeypatch.setattr(RecWorker, "_start_loop", lambda self: None)
    monkeypatch.setattr(RecWorker, "busy", property(lambda self: repairing["busy"]))
    live_app = request.getfixturevalue("live_app")
    iid = store.accounts.get_accounts()[0].id
    keys = []
    for i in range(3):
        tid = store.tracks.upsert_track(f"repair-{i}", f"Repair {i}", "Artist", None, None)
        store.tracks.set_track_genre(tid, "Techno")
        keys.append(f"repair {i}|artist")
    store.history.import_play_events(iid, [(key, f"repair-{i}", 1.0) for i, key in enumerate(keys)])
    page.route('**/taste/panels/overview*', lambda route: (
        lambda resp: route.fulfill(
            response=resp,
            body=resp.body().replace(b'every 3s', b'every 150ms'),
        )
    )(route.fetch()))
    try:
        page.goto(live_app + "/taste")
        overview = page.locator("#taste-overview-panel")
        expect(overview.get_by_role("status")).to_contain_text("Updating your music groups automatically")
        publish_keyed(store, [('Techno', keys, .9)], now=2.)
        repairing["busy"] = False
        expect(overview.locator(".taste-shift-row")).to_have_count(1, timeout=7000)
        expect(overview.locator('[hx-trigger^="every "]')).to_have_count(0)
        page.unroute('**/taste/panels/overview*')
        comparison = overview.get_by_role("table", name="Today’s listening compared with library music groups")
        expect(comparison.get_by_role("rowheader")).to_have_text("Techno")
        expect(comparison.get_by_role("cell")).to_contain_text(["Library 100%", "Today 100%"])
        expect(overview.get_by_role("status")).to_have_count(0)
        expect(overview.get_by_role("link", name=re.compile("^Model not built yet"))).to_have_count(0)
        expect(overview.locator(".taste-summary")).to_have_count(3)
        expect(page.locator("#taste-profile-panel .taste-panel-content")).to_contain_text("Loading taste profile")
        page.screenshot(path=Path(request.config.getoption('output')) / 'overview-after-background-repair.png', full_page=True)
    finally:
        page.unroute_all(behavior='ignoreErrors')


@pytest.mark.parametrize('width', [1440])
def test_populated_overview_shows_clear_before_and_after_weights(store, page, monkeypatch, request, width):
    from yt_playlist.rec.rec_worker import RecWorker

    monkeypatch.setattr(RecWorker, '_start_loop', lambda self: None)
    live_app = request.getfixturevalue('live_app')
    iid = store.accounts.get_accounts()[0].id
    keys = [f'latin {i}|artist' for i in range(4)]
    for key in keys:
        seed_catalog_track(store, key, key, 'Latin Artist', genre='Latin')
    publish_keyed(store, [('Latin', keys, .4)])
    store.rec_model.replace_rec_vectors([(keys[0], np.array([1, 0], dtype=np.float32).tobytes())])
    store.history.record_history_plays(iid, 1.0, ['song|artist'], source_timezone='UTC')
    for i in range(47):
        seed_like(store, f'action-{i}|artist', 1.0, provenance='action')
    for i in range(85):
        seed_like(store, f'sync-{i}|artist', 1.0, provenance='sync')
    for i in range(3):
        seed_dislike(store, f'disliked-{i}|artist', until=None, now=1.0)
    store.rec_signals.log_graduation('genre:latin', 'dated-support', 2, 1.25, 1.25, 1.0)
    store.rec_signals.log_graduation('era:2010', 'dated-support', 2, .997, 1.57, 1.0)
    store.rec_signals.log_graduation('artist:Hermanos Gutiérrez', 'like', 2, 1.1, 2., 1.0)

    page.set_viewport_size({'width': width, 'height': 1000})
    page.goto(live_app + '/taste')
    page.get_by_role('tab', name='Overview', exact=True).click()
    choices = page.get_by_role('link', name='See all choices & how they’re used', exact=True)
    expect(choices.locator('svg')).to_have_count(0)
    choices.click()
    expect(page.get_by_role('tab', name='Listening choices', exact=True)).to_have_attribute('aria-selected', 'true')
    page.get_by_role('tab', name='Overview', exact=True).click()
    recent = page.locator('.taste-recent-summary')
    expect(recent.get_by_role('heading', name='What’s changed in the last 7 days?')).to_be_visible()
    expect(recent.locator('.taste-preference-name')).to_have_text(['Hermanos Gutiérrez', '2010s', 'Latin'])
    expect(recent.locator('.taste-preference-meta span')).to_have_text(['Artist', 'Era', 'Genre'])
    changes = recent.locator('.taste-preference-steps > li')
    expect(changes.nth(0).locator('.taste-preference-value span')).to_have_text(['Saved'])
    expect(changes.nth(0).locator('.taste-preference-value strong')).to_have_text(['2.00×'])
    expect(changes.nth(0).locator('.taste-preference-path')).to_have_count(0)
    expect(changes.nth(1).locator('.taste-preference-value span')).to_have_text(['Before', 'After'])
    expect(changes.nth(1).locator('.taste-preference-value strong')).to_have_text(['1.575×', '1.570×'])
    expect(changes.nth(2).locator('.taste-preference-value strong')).to_have_text(['1.00×', '1.25×'])
    expect(recent.locator('.taste-preference-path')).to_have_count(2)
    expect(recent.locator('.taste-preference-direction')).to_have_text([
        'Preference updated', '0.3% less weight', '25.0% more weight'])
    expect(recent.locator('.taste-preference-source, .taste-recent-feedback')).to_have_count(0)
    expect(recent.locator('.taste-preference-key')).to_have_text('Latest updates to long-term preferences.')
    expect(recent.get_by_text('How these counts work')).to_have_count(0)
    expect(recent.get_by_text('Compare music groups')).to_have_count(0)
    expect(recent.locator('.taste-recent-listening')).to_contain_text('Those plays have dates without precise times.')
    expect(recent.locator('.taste-recent-listening time')).to_have_attribute('datetime', '1970-01-01')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    report = Path(request.config.getoption('output'))
    report.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(report / f'taste-overview-populated-{width}.png'), full_page=True)
    learning = recent.get_by_role('link', name='See learning activity')
    expect(learning.locator('svg')).to_have_count(0)
    learning.click()
    expect(page.get_by_role('tab', name='Recent & learning', exact=True)).to_have_attribute('aria-selected', 'true')


@pytest.mark.parametrize("width", [1440])
def test_playlist_influence_shows_the_whole_blend_and_links_selected_rows(live_app, store, page, width, tmp_path, request):
    iid = store.accounts.get_accounts()[0].id
    titles = ['Night drives / broken beats & "other" late discoveries',
              "Sunday slow / piano, soul and a little rain"]
    counts = [34, 22, 14, 10, 6, 5, 4, 2, 2, 1, 0]
    vectors, pids = [], []
    for i, count in enumerate(counts):
        title = titles[i] if i < len(titles) else f"Listening room {i + 1}"
        tracks = []
        for j, genre in enumerate(("Techno" if i % 2 == 0 else "Folk", "Jazz")):
            tid = store.tracks.upsert_track(f"influence-{i}-{j}", f"Blend {i} {j}", "Artist", None, None)
            store.tracks.set_track_genre(tid, genre)
            tracks.append(tid)
            vectors.append((f"blend {i} {j}|artist", np.array([1, i + 1], dtype=np.float32).tobytes()))
        pid = store.playlists.upsert_playlist(iid, f"influence-{i}", title, 2, f"influence-{i}", 0)
        store.playlists.set_playlist_tracks(pid, tracks)
        pids.append(pid)
        for play in range(count):
            store.history.record_history_plays(iid, -play * 86400.0,
                                               [f"blend {i} 0|artist"], source_timezone="UTC")
    store.rec_model.replace_rec_vectors(vectors)
    store.settings.set_setting("rec_dim", "2")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": width, "height": 1000})
    page.goto(live_app + "/taste#profile")
    influence = page.locator("#taste-playlist-influence")
    influence.scroll_into_view_if_needed()
    rows = influence.locator(".playlist-influence-row")
    expect(rows).to_have_count(4)
    expect(influence.locator(".playlist-blend-segment")).to_have_count(4)
    stats = influence.locator(".playlist-blend-stats")
    expect(stats.locator('div', has=page.get_by_text('Contributing sources', exact=True))).to_have_text('Contributing sources10')
    expect(stats.locator('div', has=page.get_by_text('Equal share', exact=True))).to_have_text('Equal share10%')
    expect(rows.first.locator(".playlist-influence-comparison")).to_have_text("about 3.4× average")
    expect(stats.locator('div', has=page.get_by_text('Top 3 influences', exact=True))).to_have_text('Top 3 influences70%')
    expect(rows.first.locator(".playlist-influence-title")).to_have_text(titles[0])
    expect(influence.locator(".scope-tag")).to_have_count(0)
    expect(rows.first.locator(".playlist-influence-plays")).to_have_text("34 matched plays")
    expect(rows.first.locator(".playlist-influence-genres")).to_contain_text("techno")
    expect(rows.last.locator(".playlist-influence-title")).to_have_text("Other 7 sources")
    expect(rows.last.locator(".playlist-influence-plays")).to_have_text("Varies")
    expect(rows.last.locator(".playlist-influence-share")).to_contain_text("30%")
    expect(influence.locator('.playlist-influence-intro, .playlist-blend-hint, .playlist-influence-footnote')).to_have_count(0)
    expect(influence).not_to_contain_text('Grey combines')
    expect(influence).not_to_contain_text('remaining shares are grouped')
    expect(rows.last.locator('.playlist-influence-genres')).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    output = Path(request.config.getoption('output'))
    influence.screenshot(path=str(output / f"playlist-blend-{width}.png"))

    ring = influence.locator(".playlist-blend-ring")
    ring.scroll_into_view_if_needed()
    bounds = ring.bounding_box()
    page.mouse.move(bounds["x"] + bounds["width"] * .75, bounds["y"] + bounds["height"] * .25)
    expect(influence.locator(".playlist-blend-center strong")).to_have_text("34%")
    page.mouse.move(0, 0)
    expect(influence.locator(".playlist-blend-center strong")).to_have_text("100%")
    rows.first.click()
    page.mouse.move(0, 0)
    expect(rows.first).to_have_attribute("aria-pressed", "true")
    expect(influence.locator(".playlist-blend-center strong")).to_have_text("34%")
    expect(influence.locator(".playlist-blend-segment.is-muted")).to_have_count(3)
    expect(influence.get_by_role("link", name="Open playlist", exact=True).filter(visible=True)).to_have_attribute("href", f"/playlist/{pids[0]}")
    influence.screenshot(path=str(output / f"playlist-blend-selected-{width}.png"))
    rows.nth(1).focus()
    rows.nth(1).press("Enter")
    expect(rows.nth(1)).to_have_attribute("aria-pressed", "true")
    expect(influence.locator(".playlist-blend-center strong")).to_have_text("22%")
    rows.nth(1).press("Escape")
    expect(influence.locator(".playlist-blend-center strong")).to_have_text("100%")
    expect(influence.locator(".playlist-blend-segment.is-muted")).to_have_count(0)
    assert errors == []


@pytest.mark.parametrize('basis', ['empty', 'equal'])
def test_playlist_influence_disappears_when_there_is_no_relative_influence(live_app, store, page, basis):
    account = store.accounts.get_accounts()[0].id
    vectors = []
    for index in range(0 if basis == 'empty' else 2):
        track = store.tracks.upsert_track(f'quiet-{index}', f'Quiet {index}', 'Artist', None, None)
        key = f'quiet {index}|artist'
        vectors.append((key, np.array([1, index + 1], dtype=np.float32).tobytes()))
        if basis == 'equal' or basis == 'single' and index == 0:
            playlist = store.playlists.upsert_playlist(account, f'quiet-list-{index}',
                f'Quiet playlist {index}', 1, f'quiet-list-{index}', 0)
            store.playlists.set_playlist_tracks(playlist, [track])
        if basis == 'history':
            store.history.record_history_plays(account, 1., [key], source_timezone='UTC')
    if vectors:
        store.rec_model.replace_rec_vectors(vectors)
        store.settings.set_setting('rec_dim', '2')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    with page.expect_response('**/taste/viz/playlist-influence') as response:
        page.goto(live_app + '/taste#profile')
        page.locator('#taste-playlist-influence').scroll_into_view_if_needed()
    assert response.value.status == 200
    expect(page.locator('#taste-playlist-influence')).to_have_count(0)
    expect(page.get_by_role('heading', name='Taste influences', exact=True)).to_have_count(0)
    expect(page.locator('.playlist-influence-empty')).to_have_count(0)


@pytest.mark.parametrize("width", [1440])
def test_feedback_uses_track_table_with_artwork_sorting_and_unban(live_app, store, page, width, tmp_path):
    title = 'Alpha "Live" & the extended recording'
    artist = "Artist's Band"
    key = identity_key(title, artist)
    store.tracks.upsert_track("feedback-alpha", title, artist, "First Album", None,
                       thumbnail="/static/nag/intro.webp")
    store.tracks.upsert_track("feedback-zeta", "Zeta Song", "Another Artist", "Last Album", None,
                       thumbnail="/static/nag/trends.webp")
    observe_rating(store, key, 'DISLIKE', now=2.0)
    seed_dislike(store, "zeta song|another artist", until=None, now=3.0)
    seed_dislike(store, "removed song|former artist", until=None, now=1.0)
    seed_like(store, "liked|artist", now=1.0)
    store.rec_model.mark_graduated_once("liked|artist", "like_grad", now=1.0)
    for kind in ("dismiss", "not_now", "more", "less", "mute"):
        store.rec_model.record_feedback("for_you", kind + "|artist", kind, now=1.0)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(live_app + "/taste#feedback")
    table = page.get_by_role("table", name="Banned tracks", exact=False)
    expect(table).to_be_visible()
    rows = table.locator("tbody tr.srow")
    expect(rows).to_have_count(3)
    expect(rows.first).to_contain_text("Zeta Song")
    expect(rows.nth(1).get_by_role("link", name="Artist's Band", exact=True)).to_have_attribute(
        'href', f'/artist?artist_id={store.artists.resolve("Artist\'s Band")}')
    assert table.locator("img.pl-thumb").evaluate_all("images => images.every(img => img.complete && img.naturalWidth > 0)")
    expect(table.locator("img.pl-thumb")).to_have_count(2)
    table.get_by_role("button", name="Song", exact=True).click()
    expect(rows.first).to_contain_text(title)
    table.get_by_role("button", name="Song", exact=True).press("Enter")
    expect(rows.first).to_contain_text("Zeta Song")
    expect(page.get_by_text("Liked tracks", exact=True)).to_be_visible()
    expect(page.get_by_text("Snoozed suggestions", exact=True)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=str(tmp_path / f"taste-feedback-{width}.png"), full_page=True)
    page.get_by_role("button", name=f"Unban {title}", exact=True).click()
    with page.expect_response('**/taste/unban') as unban:
        page.get_by_role("dialog").get_by_role("button", name="Confirm", exact=True).click()
    assert unban.value.status == 200, unban.value.text()
    assert key not in store.rec_model.disliked_identity_keys()
    expect(table.locator("tbody tr.srow")).to_have_count(2)
    expect(page.get_by_role("tab", name="Feedback", exact=True)).to_have_attribute("aria-selected", "true")
    page.get_by_role("button", name="Clear feedback and recommendation history", exact=True).click()
    page.get_by_role("dialog").get_by_role("button", name="Confirm", exact=True).click()
    expect(table.get_by_text("No banned tracks.", exact=True)).to_be_visible()
    assert not store.rec_model.disliked_identity_keys()
    assert errors == []


