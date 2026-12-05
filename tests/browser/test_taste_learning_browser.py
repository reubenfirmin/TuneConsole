"""Learning cards, signal history and saved learning controls."""
import re
from pathlib import Path

import numpy as np
import pytest
from playwright.sync_api import expect

from yt_playlist.rec import rec_params


def test_replayed_song_counts_as_two_listens_in_now_and_today(live_app, store, page):
    from tests.conftest import seed_catalog_track

    key = 'replayed song|artist'
    seed_catalog_track(store, key, 'Replayed song', 'Artist', video_id='replay-video')
    account = store.accounts.get_accounts()[0].id
    store.history.record_play_event(account, key, 'replay-video', .1)
    store.player_events.record_player_event(account, 'ended', 'replay-video', 20, 20,
                                            None, '{"outputEnded":true}', .5)
    store.history.record_play_event(account, key, 'replay-video', .75)

    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(live_app + '/taste#learning')
    windows = page.locator('.learning-windows > .listening-window')
    expect(windows.nth(0).locator('.listening-count strong')).to_have_text('2')
    expect(windows.nth(0).locator('.listening-count span')).to_have_text('listens')
    expect(windows.nth(1).locator('.listening-count strong')).to_have_text('2')
    expect(windows.nth(1).locator('.listening-count span')).to_have_text('listens')
    page.screenshot(path='/tmp/tuneconsole-replay-listens.png')

@pytest.mark.parametrize("width", [1440])
def test_learning_cards_search_page_and_explain_earlier_evidence(live_app, store, page, width, tmp_path):
    for i in range(15):
        store.rec_signals.bump_theme(f"artist:Artist {i:02}", .3 + i * .03, 1.0)
    store.rec_signals.bump_theme('artist:An artist’s "long" name & AC:DC', -.9, 1.0)
    store.rec_signals.bump_theme("genre:other:alternative metal", .6, 1.0)
    store.rec_signals.bump_theme("era:1990", .9, 1.0)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": width, "height": 1000})
    page.goto(live_app + "/taste#learning")
    expect(page.locator("#taste-learning-panel")).to_contain_text(
        "Compare recommendations with and without the listening in each window")
    cards = page.locator(".learning-card")
    expect(cards).to_have_count(6)
    artists = page.locator(".learning-card--artist")
    expect(artists.locator(".learning-entry")).to_have_count(6)
    expect(artists.locator(".learning-entry").first).to_have_attribute("aria-label", re.compile("leaned toward less of this music \\(-0.9\\)"))
    expect(artists.get_by_role("button", name="Previous artists", exact=True)).to_be_disabled()
    artists.get_by_role("button", name="Next artists", exact=True).click()
    expect(artists.locator(".learning-pagination")).to_contain_text("7–12 of 16")
    expect(artists.get_by_role("button", name="Previous artists", exact=True)).to_be_enabled()
    search = artists.get_by_role("searchbox", name="Search artists", exact=True)
    search.fill("Artist 00")
    expect(artists.locator(".learning-entry")).to_have_count(1)
    expect(artists.locator(".learning-meter-copy h4")).to_have_text("Artist 00")
    expect(artists.locator(".learning-entry").first).to_have_attribute("aria-label", re.compile(r"leaned toward more of this music \(\+0.3\)"))
    expect(artists.get_by_role("button", name="Next artists", exact=True)).to_be_hidden()
    search.fill("no match")
    expect(artists.locator(".learning-meter-copy h4")).to_have_text("No matches")
    expect(artists.locator(".learning-entry")).to_have_count(0)
    search.fill("")
    second = artists.locator(".learning-entry").nth(1)
    second.focus()
    second.press("Enter")
    expect(second).to_have_attribute("aria-pressed", "true")
    expect(second).to_have_attribute("aria-label", re.compile(r"leaned toward more of this music \(\+"))
    expect(page.locator(".learning-card--genre .learning-meter-copy h4")).to_have_text("alternative metal")
    expect(page.locator(".learning-card--era .learning-meter-copy h4")).to_have_text("1990s")
    expect(page.locator(".learning-source h3")).to_have_text(["Plays", "Likes", "More/less requests", "Skips"])
    expect(page.locator(".learning-progress-cards .learning-entry")).to_have_count(8)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=str(tmp_path / f"taste-learning-{width}.png"), full_page=True)
    assert errors == []


@pytest.mark.parametrize("width", [1440])
def test_learning_direction_filters_reach_negatives_beyond_sixty_pages(live_app, store, page, width, tmp_path):
    now = 1_700_000_000
    for i in range(365):
        store.rec_signals.bump_theme(f"artist:Positive {i:03}", .9, now + 1000 + i)
    for i in range(7):
        store.rec_signals.bump_theme(f"artist:Negative {i:02}", -.12 - i * .012, now + 100 + i)
    store.rec_signals.bump_theme("artist:Negative priority", -.06, now + 200)
    store.rec_signals.bump_theme("artist:Balanced", 0, 0)
    store.rec_signals.bump_theme("genre:jazz", .3, 1.0)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": width, "height": 1000})
    page.goto(live_app + "/taste#learning")
    artists = page.locator(".learning-card--artist")
    filters = artists.get_by_role("group", name="Filter artists by activity direction", exact=True)
    boosts = filters.get_by_role("button", name=re.compile("^More"))
    reductions = filters.get_by_role("button", name=re.compile("^Less"))
    all_rows = filters.get_by_role("button", name=re.compile("^All"))
    expect(all_rows.locator("strong")).to_have_text("374")
    expect(boosts.locator("strong")).to_have_text("365")
    expect(reductions.locator("strong")).to_have_text("8")
    expect(artists.locator(".learning-entry.is-reduction")).to_have_count(0)
    expect(artists.locator(".learning-entry-name")).to_have_text([f"Positive {i:03}" for i in range(364, 358, -1)])
    artists.get_by_role("button", name="Next artists", exact=True).click()
    reductions.click()
    expect(reductions).to_have_attribute("aria-pressed", "true")
    expect(artists.locator(".learning-entry.is-reduction")).to_have_count(6)
    expect(artists.locator(".learning-pagination")).to_contain_text("1–6 of 8")
    expect(artists.locator(".learning-meter-copy h4")).to_have_text("Negative priority")
    expect(artists.locator(".learning-entry").first).to_have_attribute("aria-label", re.compile("leaned toward less of this music \\(-0.06\\)"))
    expect(artists.locator(".learning-entry-updated").first).to_have_attribute("datetime", "2023-11-14T22:16:40.000Z")
    expect(artists.locator(".learning-entry").first).to_have_class(re.compile("is-reduction"))
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    artists.screenshot(path=str(tmp_path / f"learning-reductions-{width}.png"))
    artists.get_by_role("button", name="Next artists", exact=True).click()
    expect(artists.locator(".learning-pagination")).to_contain_text("7–8 of 8")
    boosts.click()
    expect(artists.locator(".learning-pagination")).to_contain_text("1–6 of 365")
    expect(artists.locator(".learning-entry.is-reduction")).to_have_count(0)
    expect(artists.locator(".learning-meter-copy h4")).to_have_text("Positive 364")
    search = artists.get_by_role("searchbox", name="Search artists", exact=True)
    search.fill("Negative 00")
    expect(artists.locator(".learning-meter-copy h4")).to_have_text("No matches")
    reductions.focus()
    reductions.press("Enter")
    expect(artists.locator(".learning-entry")).to_have_count(1)
    expect(artists.locator(".learning-meter-copy h4")).to_have_text("Negative 00")
    expect(search).to_have_value("Negative 00")
    expect(reductions.locator("strong")).to_have_text("8")
    all_rows.click()
    search.fill("Balanced")
    expect(artists.locator(".learning-entry").first).to_have_attribute("aria-label", re.compile(r"were balanced \(\+0\)"))
    expect(artists.locator(".learning-entry-updated")).to_have_attribute("datetime", "1970-01-01T00:00:00.000Z")
    genres = page.locator(".learning-card--genre")
    expect(genres.locator(".learning-entry")).to_have_count(1)
    genres.get_by_role("button", name=re.compile("^Less")).click()
    expect(genres.locator(".learning-meter-copy h4")).to_have_text("No activity toward less")
    expect(genres.get_by_role("button", name="Next genres", exact=True)).to_be_hidden()
    assert errors == []


def test_learning_empty_state(live_app, page):
    page.goto(live_app + "/taste#learning")
    expect(page.locator('.learning-windows')).not_to_contain_text('Recommendation changes')
    progress = page.locator(".learning-progress-cards")
    expect(progress.locator(".learning-meter-copy h4")).to_have_text(["No listening or choices yet"] * 3)
    expect(progress.locator(".learning-entry")).to_have_count(0)
    expect(page.locator(".learning-card--choices .learning-entry")).to_have_count(0)
    expect(page.locator(".learning-card--changes .learning-entry")).to_have_count(0)
    expect(page.locator(".learning-card--sources .learning-entry")).to_have_count(3)
    page.get_by_role('tab', name='Listening patterns', exact=True).click()
    patterns = page.get_by_role('region', name='Listening patterns', exact=True)
    expect(patterns).to_contain_text('No patterns yet.')


def test_listening_patterns_show_the_published_evidence(live_app, store, page, request):
    from yt_playlist.core.recurring_choice_contract import CONTEXT_POLICY, SCHEMA, SURFACE
    from yt_playlist.library.listening_window import choice_timezone
    from yt_playlist.rec import musical_character
    from yt_playlist.util import genre_catalog

    document = {'schema': SCHEMA, 'watermark': 'test-evidence', 'generation': None,
                'timezone': choice_timezone(store), 'context_policy': CONTEXT_POLICY, 'at': .5, 'expires_at': 2.,
                'audio_version': musical_character.VERSION, 'taxonomy_version': genre_catalog.REVISION,
                'listening_inputs': [0, 0, 0, 0], 'mix_facets': {},
                'vibe_selections': {'choices': 0, 'days': 0, 'developing': []},
                'live_checks': {key: {'choices': 0, 'days': 0, 'ordinary_rank': None,
                                      'pattern_rank': None, 'offered_options': None}
                                for key in ('mix_card', 'radio_seed', 'radio_switch', 'home_vibe')},
                'listening': {'direct': 41, 'generated': 831, 'days': 25, 'contexts': {}},
                'decisions': {'mix_card': {'choices': 1, 'days': 1, 'contexts': {}},
                              'radio_seed': {'choices': 0, 'days': 0, 'contexts': {}},
                              'radio_switch': {'choices': 0, 'days': 0, 'contexts': {}}}}
    store.rec_proposals.put_proposals(SURFACE, document, .5)
    page.set_viewport_size({'width': 1440, 'height': 1050})
    page.goto(live_app + '/taste#patterns')
    patterns = page.get_by_role('region', name='Listening patterns', exact=True)
    expect(patterns).to_contain_text('No patterns yet.')
    expect(patterns.locator('.listening-pattern-source')).to_have_count(0)
    expect(patterns.get_by_role('heading', name='Choice comparisons', exact=True)).to_have_count(0)
    reports = Path(request.config.getoption('output'))
    patterns.screenshot(path=str(reports / 'listening-patterns-sparse.png'))

    document['listening']['candidates'] = {'hour_day_type=8/weekend': {
        'direct': 2, 'generated': 14, 'days': 4, 'episodes': 4, 'direct_days': 2,
        'effects': {'genre:jazz': .25, 'instrumental:low': -.1}, 'aliases': {},
    }}
    document['decisions']['mix_card'] = {
        'choices': 6, 'days': 4, 'contexts': {},
        'candidates': {'day_type=weekend': {
            'choices': 3, 'days': 2, 'episodes': 3, 'started': 1,
            'effects': {'genre:jazz': .2}, 'aliases': {},
        }},
    }
    store.rec_proposals.put_proposals(SURFACE, document, .6)
    page.reload()
    played = patterns.get_by_role('region', name='Songs played patterns')
    mix = patterns.get_by_role('region', name='Mix Tape cards patterns')
    expect(patterns).not_to_contain_text('No patterns yet.')
    expect(played).to_contain_text('41 songs you played yourself and 831 automatically picked songs you finished across 25 days')
    expect(mix).to_contain_text('6 choices across 4 days')
    expect(played).to_contain_text('0 established · 1 developing')
    expect(played.locator('.listening-pattern-row--preview .listening-pattern-status')).to_have_text('Developing')
    expect(played.locator('.listening-pattern-row--preview')).to_contain_text('May favor: Jazz')
    expect(played.locator('.listening-pattern-row--preview')).to_contain_text('Difference from usual: 0.25')
    expect(played.locator('.listening-pattern-meter-fill').first).to_have_attribute('style', 'width: 100%')
    played.get_by_text('Explore all 1 situation', exact=True).click()
    played.get_by_text('Time and day · 1').click()
    expect(played).to_contain_text('2 songs you played yourself and 14 automatically picked songs you finished across 4 days in 4 sessions')
    expect(played).to_contain_text('More likely here · Jazz')
    expect(played).to_contain_text('Less likely here · More vocals')
    mix.get_by_text('Explore all 1 situation', exact=True).click()
    mix.get_by_text('Time and day · 1').click()
    expect(mix).to_contain_text('3 choices across 2 days in 3 sessions; 1 choice followed by a play')
    expect(mix).to_contain_text('0 established · 1 developing')
    patterns.screenshot(path=str(reports / 'listening-patterns-developing.png'))

    effects = {'genre:jazz/intensity:low': .5, 'vibe:energize': .3, 'instrumental:low': -.2}
    document['listening'].pop('candidates')
    document['listening']['contexts']['hour_day_type=8/weekend'] = {
        'direct': 16, 'generated': 67, 'days': 6, 'direct_days': 4,
        'validation_days': 2, 'gain': .1,
        'effects': effects, 'shares': {key: abs(value) for key, value in effects.items()}, 'aliases': {},
    }
    document['live_checks']['mix_card'] = {
        'choices': 2, 'days': 2, 'ordinary_rank': 2.5, 'pattern_rank': 1.5,
        'offered_options': 3.}
    store.rec_proposals.put_proposals(SURFACE, document, .75)
    page.reload()
    expect(played).to_contain_text('1 established · 0 developing')
    expect(played.locator('.listening-pattern-status--established').first).to_be_visible()
    expect(played.locator('.listening-pattern-row--preview').get_by_text('Weekends, 8 AM to noon')).to_be_visible()
    expect(played.locator('.listening-pattern-row--preview')).to_contain_text('Validated on 2 days')
    played.get_by_text('Explore all 1 situation', exact=True).click()
    played.get_by_text('Time and day · 1').click()
    expect(patterns).to_contain_text('16 songs you played yourself and 67 automatically picked songs you finished across 6 days')
    expect(patterns).to_contain_text('More likely here · Jazz with lower energy, Energize')
    expect(patterns).to_contain_text('Less likely here · More vocals')
    expect(patterns).not_to_contain_text('No patterns yet.')
    expect(patterns.get_by_role('heading', name='Choice comparisons', exact=True)).to_be_visible()
    expect(patterns).to_contain_text('Mix Tape cards · 2 choices across 2 days · Average chosen position: 1.50 with pattern, 2.50 without')
    patterns.screenshot(path=str(reports / 'listening-patterns-learned.png'))


def test_learning_drills_into_recent_events_and_published_support(live_app, store, page, tmp_path, request):
    from tests.conftest import seed_catalog_track
    from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE

    key = "a track|a band"
    seed_catalog_track(store, key, "A track", "A band", video_id="video-a")
    account = store.accounts.get_accounts()[0].id
    store.history.record_play_event(account, key, "video-a", .5, source_timezone="UTC")
    store.history.record_history_plays(account, .75, [("day only|another band", "yesterday")],
                                       source_timezone="UTC")
    store.rec_proposals.put_proposals(PERMANENT_SURFACE, {
        "through": 1., "weights": {"artist:A band": 1.2181818},
        "facets": {
            "artist:A band": {"support": 1.5, "days": 3, "deliberate_days": 1, "last_day": "1970-01-01",
                              "weight": 1.2181818},
            "artist:New artist": {"support": .5, "days": 2, "deliberate_days": 0, "last_day": "1969-12-31",
                                   "weight": 1.},
        },
        "evidence": {"artist:A band": [
            {"source": source, "key": key, "day": day, "vote_day": day, "amount": amount}
            for source, day, amount in [("Like", "1970-01-01", 1), ("Play", "1969-12-31", .25),
                                        ("Play", "1969-12-30", .25)]]},
    }, 1.)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": 1440, "height": 1000})
    page.goto(live_app + "/taste#learning")
    expect(page.locator(".learning-windows .listening-count strong")).to_have_text(["1", "1"])
    expect(page.locator(".learning-windows .listening-count span")).to_have_text(["listen", "listen"])
    expect(page.locator(".learning-source--play .learning-source-total")).to_have_text("2 different songs")
    expect(page.locator(".learning-source--play .learning-trend")).to_have_attribute(
        "aria-label", re.compile("influence from 30 days ago to today"))
    log = page.locator(".learning-event-log")
    log.get_by_text("Activity history", exact=True).click()
    log.get_by_text("Play · A track", exact=True).click()
    expect(log.get_by_role("link", name="A track")).to_have_attribute("href", "/track/video-a")
    expect(log.locator("details[open] .learning-event-detail")).to_contain_text("Favors more music like this.")
    expect(log.locator("details[open] .learning-event-detail")).to_contain_text(
        "Its influence on recommendations for similar songs is")
    expect(log.locator("details[open] .learning-event-detail")).to_contain_text("% of this one's original effect remains")
    expect(log.locator("details[open] .learning-event-detail")).not_to_contain_text("original influence")
    log.get_by_text("Play · day only", exact=True).click()
    expect(log.locator("details[open]").last).to_contain_text("YouTube Music history · Only the day was recorded.")
    expect(log.locator("details[open]").last).to_contain_text("50% as much as a play with an exact time")

    artists = page.locator(".learning-card--artist")
    learned = artists.locator(".learning-entry").first
    expect(learned).to_contain_text("1.5 retained votes · More")
    expect(learned).to_have_attribute("aria-label", re.compile("Listening or choices favored more of this music on 3 separate days"))
    expect(learned).to_have_attribute("aria-label", re.compile("1 included a like"))
    expect(learned).to_have_attribute("aria-label", re.compile("add up to 1.5 toward more"))
    expect(learned).to_have_attribute("aria-label", re.compile("Recommendations can change after at least 1.5 in total from 3 separate days"))
    expect(learned).to_have_attribute("aria-label", re.compile("Recommendations currently favor more of this music at ×1.22"))
    expect(learned.locator("time")).to_have_attribute("datetime", "1970-01-01")
    unconfirmed = artists.locator(".learning-entry").nth(1)
    expect(unconfirmed).to_have_attribute("aria-label", re.compile("a day with a like, confirmed choice, or repeated More/Less request"))
    expect(unconfirmed).to_contain_text("0.5 retained votes · More")
    expect(unconfirmed).not_to_contain_text("No saved adjustment yet")
    expect(artists.locator(".learning-dial-value")).to_contain_text(re.compile(r"9%\s*1.5 of 16 daily votes"))
    expect(artists.locator(".learning-dial-tick")).to_have_count(49)
    expect(artists.locator(".learning-meter-copy")).to_contain_text("Last activity 1970-01-01")
    unconfirmed.click()
    expect(artists.locator(".learning-dial-value")).to_contain_text(re.compile(r"3%\s*0.5 of 16 daily votes"))
    expect(artists.locator(".learning-meter-copy")).to_contain_text("Last activity 1969-12-31")
    learned.hover()
    expect(learned.locator(".learning-entry-tooltip")).to_be_visible()
    artists.screenshot(path=str(Path(request.config.getoption('output')) / 'learning-hover.png'))
    learned.click()
    with page.expect_response(lambda response: "/taste/learning/evidence?" in response.url):
        artists.locator(".learning-entry-wrap").first.get_by_text("Listening and choices", exact=True).click()
    expect(artists.locator(".learning-facet-events li")).to_have_count(3)
    expect(artists.locator(".learning-facet-events li").first).to_contain_text("Counts as 1 like toward recommending more music like this.")
    expect(artists.locator(".learning-facet-events li").nth(1)).to_contain_text("Counts as 0.25 likes toward recommending more music like this.")
    expect(artists.locator(".learning-facet-events")).not_to_contain_text("evidence point")
    expect(artists.locator(".learning-facet-events a").first).to_have_attribute("href", "/track/video-a")
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'learning-published-page.png'), full_page=True)
    artists.screenshot(path=str(tmp_path / "learning-published-evidence.png"))
    assert errors == []


@pytest.mark.parametrize("width", [1440])
def test_other_learning_shows_real_choices_sources_and_dated_saved_changes(live_app, store, page, width, tmp_path, request):
    from yt_playlist.rec import graduation

    store.modes.replace_modes([
        {"mode_id": mid, "label": label, "families": [["house", 1]],
         "centroid": np.array([1., 0.], dtype=np.float32), "size": 20, "rep_keys": []}
        for mid, label in [(1, 'House & "Techno"'), (2, "Acoustic")] +
                         [(mid, f"Group {mid}") for mid in range(3, 9)]], [], 1)
    store.modes.log_impressions(0, [(f"lane{mid}", mid) for mid in range(3, 9)], 5)
    store.modes.log_impressions(1, [("a", 1), ("b", 2)], 10)
    store.modes.log_impressions(2, [("a", 1)], 20)
    store.modes.log_pick(1, 2, 30)
    store.modes.log_pick(2, 2, 40)  # selections can outnumber offers
    store.rec_model.set_weight("lane:deep_cut", 2, now=1)
    graduation.graduate_facet(store, "genre:techno", -2, 200, source_label="dislike")
    for i in range(52):
        graduation.graduate_facet(store, f"artist:Artist {i:02}", 2, 100 + i, source_label="play")
    errors, panels = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("request", lambda request: panels.append(request.url) if "/taste/panels/" in request.url else None)
    page.set_viewport_size({"width": width, "height": 1000})
    page.goto(live_app + "/taste#learning")
    expect(page.locator(".learning-card")).to_have_count(6)
    choices = page.locator(".learning-card--choices")
    expect(choices.locator(".learning-dial-value")).to_contain_text(re.compile(r"2\s*mix selections"))
    expect(choices.locator(".learning-meter-copy")).to_contain_text("2 selected · 1 offered · 2 selections overall")
    expect(choices.locator(".learning-entry-name")).to_have_text(["Acoustic", 'House & "Techno"'] + [f"Group {mid}" for mid in range(3, 7)])
    expect(choices.locator(".learning-entry").first).to_have_attribute("aria-label", re.compile("2 selected · 1 offered"))
    pager_bottoms = page.locator(".learning-other .learning-pagination:visible").evaluate_all(
        "pagers => pagers.map(pager => pager.getBoundingClientRect().bottom)")
    assert len(pager_bottoms) == 2 and max(pager_bottoms) - min(pager_bottoms) <= 1
    expect(choices.locator(".learning-entry-updated").first).to_have_attribute("datetime", "1970-01-01T00:00:40.000Z")
    next_choices = choices.get_by_role("button", name="Next mix choices", exact=True)
    expect(next_choices).to_have_text("Next")
    expect(next_choices.locator("svg")).to_have_count(0)
    next_choices.click()
    expect(choices.locator(".learning-pagination")).to_contain_text("7–8 of 8")
    expect(choices.locator(".learning-entry-name").first).to_have_text("Group 7")
    choices.get_by_role("button", name=re.compile("^Chosen")).click()
    expect(choices.locator(".learning-entry-name")).to_have_text("Acoustic")
    expect(choices.locator(".learning-entry-name").first).to_have_text("Acoustic")
    choices.get_by_role("button", name=re.compile("^Unchosen")).click()
    expect(choices.locator(".learning-entry-name").first).to_have_text('House & "Techno"')
    expect(choices.locator(".learning-dial-value")).to_contain_text(re.compile(r"0\s*mix selections"))
    choices.get_by_role("searchbox", name="Search mix choices", exact=True).fill("Group 8")
    expect(choices.locator(".learning-entry-name")).to_have_text("Group 8")
    sources = page.locator(".learning-card--sources")
    expect(sources.locator(".learning-dial-value")).to_contain_text(re.compile(r"×2.00\s*current source weight"))
    expect(sources.locator(".learning-meter-copy")).to_contain_text("Neutral ×1.00 · range ×0.20 to ×3.00")
    expect(sources.locator(".learning-entry strong").first).to_have_text("×2.00")
    expect(sources.locator(".learning-entry").first).to_have_attribute("aria-label", re.compile("Saved at ×2.00"))
    expect(sources.get_by_text("No adjustment recorded", exact=True)).to_have_count(2)
    sources.get_by_role("button", name=re.compile("^Less")).click()
    expect(sources.locator(".learning-entry")).to_have_count(0)
    sources.get_by_role("button", name=re.compile("^More")).click()
    expect(sources.locator(".learning-entry-name")).to_have_text("Deep cuts")
    changes = page.locator(".learning-card--changes")
    expect(changes.locator(".learning-dial-value")).to_contain_text(re.compile(r"×0.95\s*weight saved then"))
    expect(changes.locator(".learning-entry")).to_have_count(6)
    expect(changes.locator(".learning-entry-name").first).to_have_text("Techno")
    expect(changes.locator(".learning-entry").first).to_have_attribute("aria-label", re.compile("Dislikes. Reduction of"))
    page.locator(".learning-other").screenshot(
        path=str(Path(request.config.getoption('output')) / 'other-learning-initial.png'), animations="disabled")
    changes.get_by_role("button", name=re.compile("^Boosts")).click()
    expect(changes.get_by_text('53 changes', exact=True)).to_be_visible()
    expect(changes.locator(".learning-entry-name").first).to_have_text("Artist 51")
    next_changes = changes.get_by_role("button", name="Next preference changes", exact=True)
    expect(next_changes).to_have_text("Next")
    next_changes.click()
    expect(changes.locator(".learning-pagination")).to_contain_text("7–12 of 52")
    search = changes.get_by_role('searchbox', name='Search preference changes', exact=True)
    search.fill('Artist 00')
    expect(changes.locator('.learning-entry-name')).to_have_text('Artist 00')
    search.clear()
    reductions = changes.get_by_role("button", name=re.compile("^Reductions"))
    reductions.focus()
    reductions.press("Enter")
    expect(changes.locator(".learning-entry")).to_have_count(1)
    expect(changes.locator(".learning-entry").first).to_have_attribute("aria-label", re.compile("Reduction of"))
    expect(changes.get_by_role("button", name="Next preference changes", exact=True)).to_be_hidden()
    changes.get_by_role("searchbox", name="Search preference changes", exact=True).fill("no matching step")
    expect(changes.locator(".learning-entry")).to_have_count(0)
    head_tops = page.locator(".learning-other .learning-card-head").evaluate_all(
        "heads => heads.map(head => head.getBoundingClientRect().top)")
    assert max(head_tops) - min(head_tops) <= 1
    assert all(url.endswith("/learning") for url in panels)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.locator(".learning-other").screenshot(path=str(tmp_path / f"other-learning-{width}.png"), animations="disabled")
    changes.screenshot(path=str(tmp_path / f"saved-changes-{width}.png"), animations="disabled")
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'other-learning-page.png'), full_page=True)
    choices.get_by_role("link", name="See mix choices").click()
    expect(page.get_by_role("tab", name="Listening choices", exact=True)).to_have_attribute("aria-selected", "true")
    assert errors == []


@pytest.mark.parametrize("width", [1440])
def test_learning_settings_share_compact_layout_and_preserve_edits(live_app, store, page, width, request):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": width, "height": 1000})
    page.goto(live_app + "/taste#settings/learning")
    settings = page.locator("#taste-learning-controls-settings")
    navigation = settings.get_by_role("tablist", name="Learning settings", exact=True)
    expect(navigation.get_by_role("tab")).to_have_count(4)
    expect(settings.locator("details, .card")).to_have_count(0)
    expect(settings.get_by_role("tabpanel")).to_have_count(1)
    influence_controls = settings.get_by_role("slider")
    expect(influence_controls).to_have_count(5)
    assert {control.get_attribute("id") for control in influence_controls.all()} == {
        "param-skip_transient_w", "param-facet_gain", "param-mood_alpha",
        "param-facet_mult_min", "param-facet_mult_max",
    }
    expect(settings.get_by_text('Recent music similarity influence', exact=True)).to_be_visible()
    similarity = settings.locator('#param-mood_alpha')
    with page.expect_response(lambda response: response.url.endswith('/taste/param') and response.request.method == 'POST'):
        similarity.evaluate("el => { el.value = '0.8'; el.dispatchEvent(new Event('change', {bubbles: true})); }")
    assert rec_params.get_param(store, 'mood_alpha') == .8
    influence = navigation.get_by_role("tab", name="Recent influence", exact=True)
    influence.focus()
    page.keyboard.press("ArrowDown" if width >= 1100 else "ArrowRight")
    memory = navigation.get_by_role("tab", name="Recent memory", exact=True)
    expect(memory).to_be_focused()
    expect(settings.get_by_text('Time for More/Less choices to fade halfway (days)', exact=True)).to_be_visible()
    expect(settings.get_by_text('Choose how quickly older plays, likes, skips, and More/Less requests matter less.', exact=False)).to_be_visible()
    memory_controls = settings.get_by_role("slider")
    expect(memory_controls).to_have_count(5)
    assert {control.get_attribute("id") for control in memory_controls.all()} == {
        "param-play_halflife_d", "param-mood_halflife_d", "param-like_halflife_d",
        "param-skip_halflife_d", "param-recent_horizon_days",
    }
    slider = settings.locator("#param-play_halflife_d")
    expect(slider).to_be_visible()
    slider.focus()
    expect(slider).to_be_focused()
    with page.expect_response(lambda response: response.url.endswith("/taste/param") and response.request.method == "POST"):
        page.keyboard.press("ArrowRight")
    assert rec_params.get_param(store, "play_halflife_d") == 3.5
    expect(page.locator("#taste-learning-save-status")).to_contain_text("Change saved")
    for control in settings.get_by_role("slider").all():
        assert control.bounding_box()["height"] >= 43.9  # allow subpixel layout rounding
        for described_id in control.get_attribute("aria-describedby").split():
            expect(page.locator("#" + described_id)).to_be_visible()
    bounds = settings.bounding_box()
    panel = settings.get_by_role("tabpanel").bounding_box()
    assert abs(bounds["x"] + bounds["width"] - panel["x"] - panel["width"]) <= 1
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    reports = Path(request.config.getoption('output'))
    settings.screenshot(path=str(reports / f"recent-memory-controls-{width}.png"))
    memory.focus()
    page.keyboard.press("End")
    expect(navigation.get_by_role("tab", name="Lasting preferences", exact=True)).to_be_focused()
    navigation.get_by_role("tab", name="Current session", exact=True).click()
    expect(navigation.get_by_role("tab", name="Current session", exact=True)).to_be_focused()
    expect(settings.get_by_role("slider")).to_have_count(4)
    expect(settings.get_by_text("Songs needed before this session changes picks", exact=True)).to_be_visible()
    settings.screenshot(path=str(reports / f"current-session-controls-{width}.png"))
    page.get_by_role("tab", name="Recent & learning", exact=True).click()
    page.get_by_role("tab", name="Settings", exact=True).click()
    page.get_by_role("tab", name="Learning", exact=True).click()
    expect(navigation.get_by_role("tab", name="Current session", exact=True)).to_have_attribute("aria-selected", "true")
    memory.click()
    expect(slider).to_have_value("3.5")
    page.reload()
    memory.click()
    expect(slider).to_have_value("3.5")
    influence.click()
    expect(similarity).to_have_value('0.8')
    settings.screenshot(path=str(reports / f"recent-influence-controls-{width}.png"))
    settings.get_by_role('button', name='Reset Recent music similarity influence to default', exact=True).click()
    expect(similarity).to_have_value('0.35')
    memory.click()
    with page.expect_response(lambda response: response.url.endswith("/taste/reset-param")):
        settings.get_by_role("button", name="Reset Time for plays to fade halfway (days) to default", exact=True).click()
    expect(slider).to_have_value("3")
    assert rec_params.get_param(store, "play_halflife_d") == 3
    expect(settings.get_by_role("checkbox", name="Learning enabled", exact=True)).to_have_count(0)
    assert errors == []


def test_recent_readings_follow_saved_settings_without_closing_controls(live_app, page):
    page.goto(live_app + "/taste#learning")
    reading = page.locator(".learning-source--play p")
    expect(reading).to_have_text("Half the influence after 3 days")
    page.get_by_role("tab", name="Settings", exact=True).click()
    page.get_by_role("tab", name="Learning", exact=True).click()
    settings = page.locator("#taste-learning-controls-settings")
    settings.get_by_role("tab", name="Recent memory", exact=True).click()
    half_life = page.locator("#param-play_halflife_d")
    half_life.evaluate("el => { el.value = '4'; el.dispatchEvent(new Event('change', {bubbles: true})); }")
    expect(half_life).to_be_visible()
    expect(page.locator("#taste-learning-save-status")).to_contain_text("Change saved")
    page.goto(live_app + "/taste#learning")
    expect(reading).to_have_text("Half the influence after 4 days")
    page.get_by_role("tab", name="Settings", exact=True).click()
    page.get_by_role("tab", name="Learning", exact=True).click()
    settings.get_by_role("tab", name="Recent memory", exact=True).click()
    page.get_by_role("button", name="Reset Time for plays to fade halfway (days) to default", exact=True).click()
    page.goto(live_app + "/taste#learning")
    expect(reading).to_have_text("Half the influence after 3 days")


