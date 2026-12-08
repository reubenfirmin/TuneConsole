"""Taste overview, topic navigation and listening readings."""
from tests.derived_rating_support import seed_dislike, seed_like
import pytest
from fastapi.testclient import TestClient

from yt_playlist.controllers.taste_experiments import PREFIX, TasteExperiments
from yt_playlist.core.rating_feedback import Rating
from yt_playlist.repos import radio_provenance
from yt_playlist.composition.listening_composition import layer_plays
from yt_playlist.composition import taste_reading_composition
from yt_playlist.controllers.taste_readings import TasteReadings
from yt_playlist.rec import embedding_vectors as embed, graduation, rec_params, transient
from yt_playlist.web.app import create_app
from tests.conftest import FakeClient, seed_catalog_track
from tests.group_support import publish_keyed
from tests.taste_support import _client
from tests.store_fixture_support import bounded_consumer_schema


@pytest.fixture(scope='session')
def _pristine_current_schema():
    # Page consumers use real SQL and guards with the genres present in their
    # complete datasets. Catalog curation and schema admission have their own tests.
    with bounded_consumer_schema((('jazz', 'Jazz'), ('techno', 'Techno'))) as schema:
        yield schema


@pytest.fixture(autouse=True)
def taste_routes(monkeypatch):
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, audio_vibes, taste

    # Keep the actual Taste handlers and shared template dependencies. Building
    # unrelated page routers is not part of these requests.
    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [
        module.build(ctx) for module in (app_update, audio_vibes, taste)])


def test_taste_page_renders_status_and_controls(store):
    c = _client(store)
    html = c.get("/taste").text
    assert "Taste Model" in html
    assert 'name="weight"' not in html
    assert 'name="weight"' in c.get("/taste/panels/settings").text
    assert "/taste/autotune" in c.get("/taste/panels/health").text


@pytest.mark.parametrize('already_rendered', [False, True])
def test_backend_keeps_template_sources_until_restart(store, tmp_path, monkeypatch, already_rendered):
    from yt_playlist.controllers.taste_queries import TasteQueries
    from yt_playlist.web import app as webapp

    # Reproduce an old producer alongside an edited included partial. A template
    # can be first requested after the edit, or evicted from Jinja's code cache.
    partials = tmp_path / '_partials'
    partials.mkdir()
    (partials / 'taste_panel.html').write_text('{% include "_partials/taste_vibe_accuracy.html" %}')
    accuracy = partials / 'taste_vibe_accuracy.html'
    accuracy.write_text('{{ day.day }}')
    templates = webapp.Jinja2Templates
    monkeypatch.setattr(webapp, 'Jinja2Templates', lambda **kwargs: templates(directory=str(tmp_path)))
    monkeypatch.setattr(TasteQueries, 'panel', lambda self, panel, now: {'day': {'day': 'Nov 28'}})
    client = _client(store)
    if already_rendered:
        assert client.get('/taste/panels/vibes').text == 'Nov 28'

    accuracy.write_text('{{ day.date[:4] }}: {{ day.day }}')
    assert client.get('/taste/panels/vibes').text == 'Nov 28'
    client.app.state.ctx.templates.env.cache.clear()
    assert client.get('/taste/panels/vibes').text == 'Nov 28'

    monkeypatch.setattr(TasteQueries, 'panel', lambda self, panel, now: {
        'day': {'day': 'Nov 28', 'date': '2026-11-28'}})
    restarted = _client(store)
    assert restarted.get('/taste/panels/vibes').text == '2026: Nov 28'


@pytest.mark.parametrize('storage, usage', [
    ({'deferred': True}, None),
    ({'used_bytes': 0, 'budget_bytes': 2 * 1048576, 'deferred': True}, '0.0 / 2.0 MiB'),
])
def test_listening_choices_renders_while_evidence_maintenance_is_deferred(store, storage, usage):
    store.rec_proposals.put_proposals('choice_daily', {'schema': 1, 'at': 1, 'storage': storage}, 1)

    response = _client(store).get('/taste/panels/generated')

    assert response.status_code == 200
    assert '<h2>Listening choices</h2>' in response.text
    assert 'How past choices are checked' not in response.text
    assert 'No listening choices yet.' in response.text
    assert 'name="weight"' not in response.text
    assert 'Saved choice history:' not in response.text


def test_taste_shell_and_overview_do_not_compute_hidden_tabs(store, monkeypatch):
    c = _client(store)

    def unexpected(*args, **kwargs):
        raise AssertionError("Hidden tab data was loaded")

    monkeypatch.setattr(store.rec_evidence, "rec_baskets", unexpected)
    monkeypatch.setattr(TasteReadings, "model_transparency", unexpected)
    monkeypatch.setattr(TasteReadings, "generated_playlists", unexpected)
    monkeypatch.setattr(embed, "load_vectors", unexpected)
    assert c.get("/taste").status_code == 200
    response = c.get("/taste/panels/overview")
    assert response.status_code == 200
    assert "Your Library by genre" in response.text
    assert "What’s changed in the last 7 days?" in response.text
    assert 'type="range"' not in response.text
    experiment = c.get("/taste/panels/experiment")
    assert experiment.status_code == 200
    assert "Saved starting points" in experiment.text
    assert "Preview &amp; compare" in experiment.text
    assert "Save your current ranking settings here" in experiment.text
    assert "Back up or reset live settings" in experiment.text
    assert "/taste/checkpoint/restore" in experiment.text
    assert "/taste/reset-all" in experiment.text
    settings = c.get("/taste/panels/settings").text
    assert "/taste/checkpoint/restore" not in settings
    assert "/taste/reset-all" not in settings
    assert 'aria-label="Experiment tools"' in experiment.text
    for topic in ("starting", "preview"):
        assert f'id="taste-experiment-{topic}-tab"' in experiment.text
        assert f'id="taste-experiment-{topic}-panel"' in experiment.text
    assert c.get("/taste/panels/unknown").status_code == 404


@pytest.mark.parametrize("source,explanation", [
    ("radio", "None of today’s tracks could be matched to your music groups."),
    ("dated", "Those plays have dates without precise times."),
    ("unmapped", "None of today’s tracks could be matched to your music groups."),
    ("quiet", "No listening recorded today."),
])
def test_overview_shows_weekly_model_inputs_when_the_play_comparison_is_unavailable(store, source, explanation):
    now = 20 * 86400.0
    client = _client(store, now=now)
    iid = store.accounts.get_accounts()[0].id
    keys = [f'jazz {i}|artist' for i in range(4)]
    for key in keys:
        seed_catalog_track(store, key, key, 'Jazz Artist', genre='Jazz')
    publish_keyed(store, [('Jazz', keys, .5)], now=now)
    with store._lock, store.conn:
        radio_provenance.remember(store.conn, 'radio', iid)
    if source in ("radio", "unmapped"):
        store.history.record_play_event(iid, "song|artist", "v1", now,
                                        playlist_ytm_id="radio" if source == "radio" else None,
                                        source_timezone="UTC")
    elif source == "dated":
        store.history.record_history_plays(iid, now, ["song|artist"], source_timezone="UTC")
    elif source == "quiet":
        store.history.record_play_event(iid, "song|artist", "v1", now - 3600, source_timezone="UTC")
    seed_like(store, "liked|artist", now - 6 * 86400, provenance="action")
    seed_like(store, "synced|artist", now, provenance="sync")
    seed_dislike(store, "disliked|artist", now + 86400, now - 2 * 86400)
    store.rec_signals.log_graduation("era:1990", "like", 2, 1.1, 1.1, now - 5 * 86400)

    html = client.get("/taste/panels/overview").text

    assert explanation in html
    assert '<h2>What’s changed in the last 7 days?</h2>' in html
    assert '>1990s</strong>' in html and '<span>Saved</span>' in html
    assert '>1.10×</strong>' in html
    assert 'taste-preference-before' not in html  # This older nudge did not record its applied ratio.
    assert '<span>Era</span>' in html
    assert "Saved preference changes" not in html
    assert html.index('1990s</strong>') < html.index('Today’s listening</h3>')
    assert '<h3>Ratings</h3>' not in html
    assert 'How these counts work' not in html
    assert 'Repeated listening and choices' not in html
    assert 'Compare music groups' not in html
    assert "matched tracks" not in html
    assert "At least 3" not in html
    assert 'href="#learning"' in html


def test_overview_shows_preference_changes_even_without_a_content_model_or_music_groups(store):
    seed_like(store, "liked|artist", 1, provenance="action")

    html = _client(store).get("/taste/panels/overview").text

    assert '<h3>Ratings</h3>' not in html
    assert "This comparison appears once your library has been grouped" in html
    assert "matched tracks" not in html


def test_overview_shows_todays_grouped_listening_with_sparse_matches(store):
    now = 20 * 86400.0 + 3600
    client = _client(store, now=now)
    account = store.accounts.get_accounts()[0].id
    jazz = [f'jazz {i}|artist' for i in range(20)]
    techno = [f'techno {i}|artist' for i in range(60)]
    groups = [('Jazz', jazz, .9), ('Techno', techno, .1)]
    for genre, keys, _ in groups:
        for key in keys:
            seed_catalog_track(store, key, key, key, video_id=f'v-{key}', genre=genre)
    publish_keyed(store, groups, now=now)
    for i, key in enumerate([jazz[0], *(f'other {j}|artist' for j in range(13))]):
        store.history.record_play_event(account, key, f'v-{key}', now - i, source_timezone='UTC')

    response = client.get('/taste/panels/overview')
    html = response.text

    recent = response.context['viz']['recent']
    assert recent['n'] == 1, recent
    assert '<strong>14</strong> different tracks played today.' in html
    assert 'Based on 1 track matched to your music groups.' in html
    assert '<strong role="rowheader">Jazz</strong>' in html
    assert '<strong role="rowheader">Techno</strong>' not in html


def test_genre_coverage_counts_tracks_instead_of_weighted_plays(store):
    c = _client(store)
    iid = store.accounts.get_accounts()[0].id
    tagged = store.tracks.upsert_track("tagged", "Tagged", "Artist", None, None)
    store.tracks.set_track_genre(tagged, "Jazz")
    store.tracks.upsert_track("untagged", "Untagged", "Artist", None, None)
    for day in range(4):
        store.history.record_history_plays(iid, day * 86400.0, ["tagged|artist"], source_timezone="UTC")

    html = c.get("/taste/model-status").text

    assert "Genre coverage" in html
    assert "1 of 2 Library recordings have a genre tag" in html
    assert "50%" in html


def test_model_health_explains_why_a_tagged_singleton_is_not_modeled(store):
    entry = store.tracks.upsert_track("only", "Only song", "Solo artist", None, 180)
    store.tracks.set_track_genre(entry, "Jazz")

    html = _client(store).get("/taste/model-status").text

    assert "1 of 1 Library recordings have a genre tag" in html
    assert "1 is not yet placed in the song similarity map" in html
    assert "Sharing an album, playlist, artist, listening day" in html
    assert "1</strong> qualifies as a song but does not yet have a usable link" in html


def test_model_selection_is_automatic_and_old_manual_route_cannot_start_a_sweep(store):
    c = _client(store)
    r = c.post("/taste/autotune")
    assert r.status_code == 409
    assert "automatically" in r.text
    assert "HX-Refresh" not in r.headers
    # Status endpoint is reachable and renders the fragment.
    s = c.get("/taste/autotune-status")
    assert s.status_code == 200


def test_taste_page_shows_controls_for_current_listener_policy(store):
    html = _client(store).get("/taste/panels/settings").text
    assert 'class="taste-settings-section taste-settings-layout"' in html
    for label in ("Recent influence", "Recent memory", "Current session", "Lasting preferences"):
        assert f'aria-label="{label}"' in html
    # Each setting has one home, including the formerly nested advanced controls.
    for param in rec_params.PARAMS:
        if param.group in ("transient", "graduation") and param.name not in rec_params.SEMANTIC_PARAMS:
            expected = int(param.name not in ('now_window_h', 'weight_revert_halflife_d'))
            assert html.count(f'id="param-{param.name}"') == expected, param.name
    assert 'id="param-graduation_enabled"' not in html
    assert "Learning paused" not in html
    assert "Learning enabled" not in html
    assert 'id="param-play_transient_w"' in html
    assert 'id="taste-learning-controls-settings"' not in _client(store).get("/taste/panels/learning").text


def test_taste_page_has_one_bar_of_section_tabs(store):
    iid = store.accounts.upsert_account("main", None, True)
    c = TestClient(create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1.0),
                   base_url="http://127.0.0.1")
    html = c.get("/taste").text
    assert 'aria-label="Taste Model sections"' in html
    page = html.split('<main id="app-page"', 1)[1].split('</main>', 1)[0]
    assert page.count('role="tablist"') == 1
    assert html.index('id="taste-overview-tab"') < html.index('id="taste-settings-tab"') < html.index('id="taste-experiment-tab"')
    assert 'id="taste-recommendations-tab"' not in html
    assert 'id="taste-patterns-tab"' in html
    assert "Model health" in html and "Feedback" in html
    assert "Recent activity" not in html
    html = c.get("/taste/panels/learning").text
    assert "Recent activity" in html
    assert "Preference activity" in html
    assert "Listening now and today" in html
    assert "Listening patterns" not in html
    assert "Earlier listening and choices are shown while lasting preferences are updated." in html
    assert "The four layers" not in html
    patterns = c.get("/taste/panels/patterns").text
    assert 'id="listening-patterns-title"' in patterns
    assert 'TuneConsole looks for music you tend to choose' not in patterns
    assert 'Later plays still need to agree' not in patterns
    assert 'Did these patterns help?' not in patterns


def test_learning_tab_does_not_load_style_or_similarity_models(store, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("Learning must not load the other tabs' models")

    monkeypatch.setattr(TasteReadings, "model_transparency", unexpected)
    monkeypatch.setattr(embed, "load_content_vectors", unexpected)
    monkeypatch.setattr(embed, "load_vectors", unexpected)
    store.rec_signals.bump_theme("artist:AC:DC", .6, 1.0)
    response = _client(store).get("/taste/panels/learning")
    assert response.status_code == 200
    assert "AC:DC" in response.text
    assert response.text.count('class="learning-card learning-card--') == 6


def test_recent_activity_and_scoring_use_every_eligible_track_in_the_window(store):
    day = 86400
    now = 100 * day
    cutoff = now - 30 * day
    store.settings.set_setting(rec_params.SETTING_PREFIX + 'recent_play_limit', '5')
    store.settings.set_setting(PREFIX + 'old:name', 'Old profile')
    store.settings.set_setting(PREFIX + 'old:recent_play_limit', '5')
    experiments = TasteExperiments(store.settings, store.rec_model)
    assert 'recent_play_limit' not in experiments.current()
    assert 'recent_play_limit' not in experiments.profiles()['old']['values']
    iid = store.accounts.upsert_account("main", None, True)
    recent = [(f"recent-{i:02}|artist", f"v{i}", now - 3600 - i * 60) for i in range(50)]
    for key, title, artist in (("boundary-track|play band", "Boundary-track", "Play Band"),
                                ("boundary-like|like band", "Boundary-like", "Like Band")):
        seed_catalog_track(store, key, title, artist, video_id=key.partition('|')[0])
    store.history.import_play_events(iid, [
        *recent,
        ("recent-00|artist", "v0", now - 19 * day),
        ("older-track|artist", "older", now - 20 * day),
        ("boundary-track|play band", "boundary-track", cutoff),
        ("outside-track|artist", "outside", cutoff - 1),
        ("future-track|artist", "future", now + 1),
    ])
    graduation.apply_ratings(store, {
        **{f'liked-{i:02}|artist': Rating('LIKE', now - i, 'action') for i in range(50)},
        'older-like|artist': Rating('LIKE', now - 20 * day, 'action'),
        'boundary-like|like band': Rating('LIKE', cutoff, 'action'),
        'outside-like|artist': Rating('LIKE', cutoff - 1, 'action'),
        'future-like|artist': Rating('LIKE', now + 1, 'action'),
        'sync-like|artist': Rating('LIKE', now, 'sync'),
    })
    store.rec_model.record_feedback('other', 'liked-00|artist', 'like', 'action', scope='repeat', now=now - day)

    reading = taste_reading_composition.read(store, 'learning_progress', now)
    _, play_inputs, like_inputs, _ = transient.recent_sources(store, now)
    assert dict(play_inputs)['recent-00|artist'] == recent[0][2]
    assert dict(like_inputs)['liked-00|artist'] == now
    for card, inputs in zip(reading['activity'][:2], (play_inputs, like_inputs)):
        assert card['count'] == len(inputs) == 52
        assert len(card['trend']) == 31
        assert {event['keys'][0] for event in reading['events']
                if event['kind'] == card['key'] and event['strength'] > 0} == set(dict(inputs))
        weight = rec_params.get_param(store, card['key'] + '_transient_w')
        half_life = rec_params.get_param(store, card['key'] + '_halflife_d')
        assert card['trend'][10] == pytest.approx(
            weight * (1 + 2 ** (-10 / half_life)))
        assert card['trend'][-1] == pytest.approx(sum(
            event['strength'] for event in reading['events'] if event['kind'] == card['key']))
    leans = transient.facet_leans(store, now)
    for artist, kind in (('Play Band', 'play'), ('Like Band', 'like')):
        weight = rec_params.get_param(store, kind + '_transient_w')
        half_life = rec_params.get_param(store, kind + '_halflife_d')
        assert leans['artist:' + artist] == pytest.approx(weight * 2 ** (-30 / half_life))

    response = _client(store, now=now).get("/taste/panels/learning")
    assert response.status_code == 200
    assert response.text.count('52</strong>') == 2
    assert 'selected for Recent taste' not in response.text and 'Listening history only' not in response.text
    assert all(label in response.text for label in ('older-track', 'Boundary-track', 'older-like', 'Boundary-like'))
    assert all(label not in response.text for label in ('outside-track', 'outside-like', 'future-track',
                                                       'future-like', 'sync-like'))


def test_model_health_kpis_render_without_loading_listening_models(store, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("Model KPIs must not load listening models")

    monkeypatch.setattr(TasteReadings, "centroid_tilt_panel", unexpected)
    monkeypatch.setattr(TasteReadings, "playlist_influence_panel", unexpected)
    monkeypatch.setattr(embed, "load_vectors", unexpected)
    store.settings.set_setting("rec_embed_method", "item2vec")
    store.settings.set_setting("rec_dim", "64")
    c = _client(store)
    for path in ("/taste/panels/health", "/taste/model-status"):
        r = c.get(path)
        assert r.status_code == 200
        assert "Library recordings modeled" in r.text
        assert "How songs are compared" in r.text and "Listening order" in r.text
        assert "64<small> numbers per song</small>" in r.text
        assert "model-health-details" not in r.text
        assert "Recent sound" not in r.text
        assert "Playlist influence" not in r.text


def test_taste_listening_readings_have_separate_destinations(store, monkeypatch):
    import numpy as np

    def unexpected(*args, **kwargs):
        raise AssertionError("This reading must not load the other reading's model")

    client = _client(store)
    with monkeypatch.context() as m:
        m.setattr(TasteReadings, "playlist_influence_panel", unexpected)
        sound = client.get("/taste/viz/recent-sound")
        assert sound.status_code == 200
        assert "No listening or choices with genre information yet" in sound.text
        assert 'aria-label="Comparison periods"' not in sound.text
        vectors = []
        for index, genre in enumerate(('Jazz', 'Techno')):
            key = f'sound {index}|artist'
            seed_catalog_track(store, key, f'Sound {index}', 'Artist', genre=genre)
            vectors.append((key, np.eye(2, dtype=np.float32)[index].tobytes()))
        store.rec_model.replace_rec_vectors(vectors)
        store.rec_model.record_feedback('for_you', vectors[0][0], 'more', now=.5)
        sound = client.get("/taste/viz/recent-sound")
        assert sound.status_code == 200
        assert 'aria-label="Comparison periods"' in sound.text
        assert 'Today · since midnight' in sound.text
        assert 'Recent · last ' in sound.text
        assert 'aria-label="Jazz"' in sound.text
        assert 'No listening or choices with genre information yet' not in sound.text
    with monkeypatch.context() as m:
        m.setattr(TasteReadings, "centroid_tilt_panel", unexpected)
        influence = client.get("/taste/viz/playlist-influence")
        assert influence.status_code == 200
        assert influence.text.strip() == ""  # No influence breakdown before there is evidence.

    profile = client.get("/taste/panels/profile").text
    learning = client.get("/taste/panels/learning").text
    health = client.get("/taste/panels/health").text
    assert 'hx-get="/taste/viz/playlist-influence"' in profile
    assert 'hx-get="/taste/viz/recent-sound"' not in profile
    assert 'hx-get="/taste/viz/recent-sound"' in learning
    assert 'hx-get="/taste/viz/playlist-influence"' not in learning
    assert "How songs are compared" in health and "Comparison detail" in health
    assert "Recent sound" not in health and "Playlist influence" not in health
    assert "Track similarity model</h2>" not in health


@pytest.mark.parametrize('playlist', [None, 'radio', 'generated'])
def test_taste_page_shows_now_reading_from_published_groups(store, playlist):
    keys = [f'techno {i}|artist' for i in range(12)]
    for i, key in enumerate(keys):
        seed_catalog_track(store, key, f'Techno {i}', 'Artist', video_id=f'techno-{i}', genre='Techno')
    publish_keyed(store, [('Techno', keys, .9)])
    iid = store.accounts.upsert_account("main", None, True)
    now = 100_000.0
    if playlist == 'radio':
        with store._lock, store.conn:
            radio_provenance.remember(store.conn, playlist, iid)
    elif playlist == 'generated':
        store.playlists.upsert_playlist(iid, playlist, 'Generated mix', 3, 'mix', now - 600)
        store.playlists.mark_generated_playlist(playlist)
    for i in (2, 1, 0):
        store.history.record_play_event(iid, keys[i], f'techno-{i}', now - i * 60,
                                        playlist_ytm_id=playlist, source_timezone='UTC')
    assert store.history.import_play_events(iid, [(keys[3], 'techno-3', now - 30)]) == 1

    c = TestClient(create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: now),
                   base_url="http://127.0.0.1")
    html = c.get("/taste/panels/profile").text
    assert "How recommendation layers work" in html
    assert "Techno" in html
    assert "3 distinct tracks matched." in html
    assert "4 distinct tracks matched." in html
    assert "100%" in html               # single-mode ribbon segment share, in the tooltip
    if playlist:
        assert '0 of 3 eligible matches.' in html
        assert '1 of 3 eligible matches.' in html
        assert html.count('Too few to guide group recommendations.') == 2
    else:
        assert '3 eligible matches for group recommendations (3 required).' in html
        assert '4 eligible matches for group recommendations (3 required).' in html
        assert 'Too few to guide group recommendations.' not in html
    assert set(layer_plays(store, now).current) == (set() if playlist else set(keys[:3]))
    assert set(layer_plays(store, now).today) == ({keys[3]} if playlist else set(keys[:4]))


def test_taste_page_hides_now_and_session_reading_when_quiet(store):
    # No modes, no recent plays -> below the confidence gate. The card stays, the fast rows go quiet.
    html = _client(store).get("/taste/panels/profile").text
    assert "How recommendation layers work" in html
    assert "Music groups are still forming." in html
    assert "0/0 plays matched" not in html


def test_taste_page_draws_the_full_chain_on_a_facet_axis(store):
    # #88: wherever the page contrasts permanent and transient it must draw every layer that exists
    # on that axis - here, the whole multiplier chain, not just a share and a shrug.
    iid = store.accounts.upsert_account("main", None, True)
    t = store.tracks.upsert_track("vj", "Song", "Band", None, None)
    store.tracks.set_track_genre(t, "Jazz")
    store.history.record_history_plays(iid, 1.0, ["song|band"], source_timezone="UTC")
    html = _client(store).get("/taste/panels/profile").text
    assert "Genre families" in html
    for cap in ("What you play", "Saved", "Recent", "Combined"):
        assert cap in html
    assert "Recent multiplier" in html
    assert "= Combined multiplier" in html
