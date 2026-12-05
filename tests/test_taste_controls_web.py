"""Taste control rendering, parameter persistence and recovery checkpoints."""
import json
import numpy as np
import pytest
from html.parser import HTMLParser
from fastapi.testclient import TestClient

from yt_playlist.rec import rec_params
from yt_playlist.web.app import create_app
from tests.conftest import FakeClient, _track
from tests.taste_support import _client
from tests.store_fixture_support import (
    _file_consumer_store, bounded_consumer_schema, native_sql_calls,
    reuse_reporting_reader, without_query_timing,
)
from tests.recommendation_support import seed_publication_subjects
from tests.home_fixture_support import returning_listener, without_metadata_providers


@pytest.fixture
def checkpoint_controls(monkeypatch, without_metadata_providers):
    from fastapi import APIRouter
    from yt_playlist.rec import candidate_refresh
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, audio_vibes, taste

    # Checkpoint persistence owns the real controls and rendered checkpoint;
    # background candidate ranking and other feature routers are lower inputs.
    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [
        module.build(ctx) for module in (app_update, audio_vibes, taste)])
    monkeypatch.setattr(webapp, 'build_bridge_route', lambda ctx: APIRouter())
    monkeypatch.setattr(candidate_refresh, 'due', lambda *args: False)


@pytest.fixture(scope='module')
def controls_schema():
    with bounded_consumer_schema((), snapshot_guards=False) as schema:
        yield schema


@pytest.fixture
def duration_store(monkeypatch, tmp_path, controls_schema, without_metadata_providers):
    """Real control SQL and rendering, below vocabulary and reader admission."""
    from fastapi import APIRouter
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, audio_vibes, taste

    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [
        module.build(ctx) for module in (app_update, audio_vibes, taste)])
    monkeypatch.setattr(webapp, 'build_bridge_route', lambda ctx: APIRouter())

    with _file_consumer_store(tmp_path, controls_schema, snapshot_guards=False) as database:
        with reuse_reporting_reader(database, monkeypatch):
            yield database

def test_retired_source_weight_cannot_be_saved_or_learned(store):
    client = _client(store)
    response = client.post("/taste/weight", data={"axis": "lane:explore", "weight": "1.3"})
    assert response.status_code == 400
    assert store.settings.get_setting("taste_settings_checkpoint_v1") is None
    for kind in ("more", "less", "dismiss", "not_now"):
        response = client.post("/recs/feedback", data={"item": "old catalog track|artist",
                                                     "kind": kind, "lane": "explore"})
        assert response.status_code == 200
    assert "lane:explore" not in store.rec_model.weight_records()


def test_preference_binding_knob_is_on_the_page_and_round_trips(store):
    """The axis_weight_cap knob decides whether a stated genre preference tilts the ranking or
    replaces it, so it remains reachable and reversible in diagnostic controls."""
    from yt_playlist.rec import rec_params
    from yt_playlist.rec.scoring import AXIS_WEIGHT_UNBOUNDED
    c = _client(store)

    html = c.get("/taste/panels/settings").text
    assert 'aria-label="Ranking &amp; feedback"' in html
    assert "Fine-tune your preferences" not in html
    assert "Preference strength" in html
    assert 'id="param-axis_weight_cap"' in html
    assert 'id="param-bandit_window_d"' in html
    assert 'id="param-bandit_exploration"' not in html
    assert 'id="param-bandit_size_power"' not in html
    assert rec_params.get_param(store, "axis_weight_cap") == 1.4

    assert c.post("/taste/param", data={"name": "axis_weight_cap", "value": "1.4"}).status_code == 200
    assert rec_params.get_param(store, "axis_weight_cap") == 1.4

    assert c.post("/taste/reset-param", data={"name": "axis_weight_cap"}).status_code == 200
    assert rec_params.get_param(store, "axis_weight_cap") == 1.4


def test_taste_page_separates_semantic_controls_from_topic_settings(store):
    html = _client(store).get("/taste/panels/settings").text
    assert "Main controls" in html
    assert html.count('role="tablist"') == 3
    assert 'aria-label="Settings sections"' in html
    assert 'aria-label="Features"' in html
    for topic in ("main", "genres", "features", "learning", "mix"):
        assert f'id="taste-settings-{topic}-tab"' in html
        assert f'id="taste-settings-{topic}-panel"' in html
    assert "Use Experiment to compare" in html
    assert 'id="taste-settings-reset-tab"' not in html
    assert 'id="taste-checkpoint"' not in html
    assert 'id="taste-preview"' not in html
    assert "/taste/reset-all" not in html
    assert 'id="taste-mix-settings"' in html
    assert 'id="taste-learning-controls-settings"' in html
    for name in rec_params.SEMANTIC_PARAMS:
        assert html.count(f'id="param-{name}"') == 1


def test_maximum_track_length_setting_controls_generated_playlists(duration_store):
    from yt_playlist.library.playlist_generated import create_generated_playlist

    store = duration_store
    client = _client(store)
    html = client.get("/taste/panels/settings").text
    panel = html.split('id="taste-feature-home"', 1)[1].split('</section>', 1)[0]
    assert 'id="param-max_track_minutes"' in panel
    assert "Maximum track length (minutes)" in panel
    assert 'Default 20' in panel
    assert client.post("/taste/param", data={"name": "max_track_minutes", "value": "120"}).status_code == 200

    remote = FakeClient(catalog={'concert': _track('concert', 'Concert', 'Artist')},
                        song_durations={"concert": 7200})
    account_id = store.accounts.upsert_account("main", None, True)
    result = create_generated_playlist(store, "Gen", [{"video_id": "concert"}], remote, 1,
                                       account_id=account_id)
    assert result["added"] == 1
    assert client.post("/taste/reset-param", data={"name": "max_track_minutes"}).status_code == 200
    assert rec_params.get_param(store, "max_track_minutes") == 20
    with pytest.raises(ValueError, match="maximum track length"):
        create_generated_playlist(store, "Gen", [{"video_id": "concert"}], remote, 2,
                                  account_id=account_id)
    assert len(remote.created) == 1


def test_taste_page_uses_sliders_not_number_fields(store):
    iid = store.accounts.upsert_account("main", None, True)
    c = TestClient(create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1.0),
                   base_url="http://127.0.0.1")
    html = c.get("/taste/panels/settings").text
    assert 'type="range"' in html                 # knobs are sliders now
    assert 'type="number"' not in html            # ...not typed number fields
    assert "/taste/param" in html                 # scalar knobs post here
    assert "Mix source weights" in html
    assert "Mix source weights" not in c.get("/taste/panels/generated").text
    assert "By feature" in html


def test_taste_page_renders_steering_and_exclusion_for_tagged_library(store):
    iid = store.accounts.upsert_account("main", None, True)
    t = store.tracks.upsert_track("v1", "Song", "Band", None, None)
    store.tracks.set_track_genre(t, "Techno")
    store.history.record_history_plays(iid, 1.0, ["song|band"], source_timezone="UTC")
    c = TestClient(create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1.0),
                   base_url="http://127.0.0.1")
    html = c.get("/taste/panels/settings").text
    assert 'id="genre-preference-techno"' in html
    assert 'aria-label="Exclude Techno for this session"' in html
    assert '100% of listening with genre tags' in html


def test_taste_controls_round_trip(store):
    c = _client(store)
    assert c.post("/taste/weight", data={"axis": "lane:deep_cut", "weight": "0.5"}).status_code == 200
    assert store.rec_model.get_weights(now=1.0)["lane:deep_cut"] == 0.5
    assert c.post("/taste/reset-weights").status_code == 200
    assert store.rec_model.get_weights() == {}
    store.rec_model.record_feedback("for_you", "a|b", "dismiss", now=1.0)
    assert c.post("/taste/clear-feedback").status_code == 200
    assert store.rec_model.suppressed_keys("for_you", now=2.0) == set()


def test_taste_recall_fragment(store):
    c = _client(store)
    r = c.get("/taste/recall")
    assert r.status_code == 200
    assert 'Preparing prediction checks in the background.' in r.text
    assert '1-day test period' not in r.text
    assert store.rec_proposals.get_proposals('model_health') is None


def test_taste_recall_fragment_uses_prepared_results(store):
    from yt_playlist.rec import model_health

    c = _client(store)
    assert model_health.prepare(store, 1.0)
    r = c.get('/taste/recall')
    assert r.status_code == 200
    assert 'Preparing prediction checks in the background.' not in r.text
    assert "1-day test period" in r.text


def test_taste_param_saves_and_marks_sample_stale(store):
    c = _client(store)
    r = c.post("/taste/param", data={"name": "comfort_recency_full_days", "value": "60"})
    assert r.status_code == 200
    assert r.headers.get("hx-refresh") != "true"          # no full reload (the old "flashing" cause)
    assert r.headers.get("hx-trigger") == "taste-stale"   # marks the live sample stale instead
    assert rec_params.get_param(store, "comfort_recency_full_days") == 60


def test_taste_param_is_clamped(store):
    c = _client(store)
    c.post("/taste/param", data={"name": "breadth_bias", "value": "9"})
    assert rec_params.get_param(store, "breadth_bias") == 1.0   # max


def test_retired_genre_familiarity_control_cannot_be_saved_or_restored(store):
    c = _client(store)
    key = 'rec_param:palette_absence_penalty'
    store.settings.set_setting('taste_settings_checkpoint_v1', json.dumps({
        'saved_at': 1.0, 'params': {key: '1.5', 'rec_param:breadth_bias': '-0.5'},
        'weights': [],
    }))
    html = c.get('/taste/panels/settings').text
    assert 'Favor familiar genres' not in html
    assert 'palette_absence_penalty' not in html
    assert c.post('/taste/param', data={'name': 'palette_absence_penalty', 'value': '1.5'}).status_code == 200
    assert c.post('/taste/checkpoint/restore').status_code == 200
    assert store.settings.get_setting(key) is None
    assert rec_params.get_param(store, 'breadth_bias') == -0.5
    assert c.post('/taste/reset-all').status_code == 200
    assert rec_params.get_param(store, 'breadth_bias') == 0.0


def test_retired_onboarding_control_cannot_be_saved_or_restored(store):
    c = _client(store)
    retired = ('onboard_coverage_min', 'onboard_library_min', 'onboard_feedback_min')
    old_key = 'rec_param:onboard_feedback_min'
    store.settings.set_setting(old_key, '3')
    store.settings.set_setting("taste_settings_checkpoint_v1", json.dumps({
        "saved_at": 1.0, "params": {**{rec_params.SETTING_PREFIX + name: '100' for name in retired},
                                  'rec_param:erosion_view_cap': '5'},
        "weights": [],
    }))
    html = c.get("/taste/panels/settings").text
    assert 'Getting started' not in html
    for name in retired:
        assert name not in html
        assert c.post("/taste/param", data={"name": name, "value": "100"}).status_code == 200
    assert c.post("/taste/checkpoint/restore").status_code == 200
    assert rec_params.get_param(store, 'erosion_view_cap') == 5
    for name in retired:
        assert c.post("/taste/reset-param", data={"name": name}).status_code == 200
        assert store.settings.get_setting(rec_params.SETTING_PREFIX + name) == ('3' if name == 'onboard_feedback_min' else None)
    assert c.post('/taste/reset-all').status_code == 200
    assert rec_params.get_param(store, 'erosion_view_cap') == 3
    assert store.settings.get_setting(old_key) == '3'


def test_taste_genre_weight_uses_genre_band(store):
    c = _client(store)
    # a genre axis may be muted to 0 (band [0,2]); the lane band [0.2,3.0] must not floor it
    assert c.post("/taste/weight", data={"axis": "genre:rock", "weight": "0"}).status_code == 200
    assert store.rec_model.get_weights(now=1.0)["genre:rock"] == 0.0


def test_genre_preference_steers_relative_to_learned_taste_and_clears_only_one_axis(store, checkpoint_controls):
    client = _client(store)
    store.rec_model.set_weight('genre:rock', 1.4, now=1)
    store.rec_model.set_weight('genre:jazz', 0, lo=0, now=1)
    store.rec_model.set_session_weight('genre:pop', .6, now=1, lo=0)
    store.rec_model.set_session_weight('genre:rock', .75, now=1, lo=0)
    records = store.rec_model.weight_records()

    def choose(family, choice):
        position = {'less': '0', 'usual': '1', 'more': '2', 'exclude': 'exclude'}[choice]
        return client.post('/taste/genre-preference', data={'family': family, 'choice': position})

    for choice, expected in [('more', 1.75), ('less', 1.12), ('exclude', 0.), ('usual', 1.4)]:
        assert choose('rock', choice).status_code == 200
        assert store.rec_model.get_weights(now=1)['genre:rock'] == pytest.approx(expected)
    assert client.post('/taste/genre-preference', data={'family': 'rock', 'choice': '3'}).status_code == 400
    assert 'Excluded by a saved preference' in choose('jazz', 'more').text
    assert store.rec_model.get_session_weights(now=1) == {'genre:pop': .6}
    assert store.rec_model.weight_records() == records


@pytest.mark.parametrize('baseline', [.2, 2.4, 3.])
def test_genre_preference_stays_directional_across_saved_weights(store, checkpoint_controls, baseline):
    client = _client(store)
    axis = 'genre:techno'
    store.rec_model.set_weight(axis, baseline, now=1)

    for position, expected in [('2', baseline * 1.25), ('0', baseline * .8), ('1', baseline)]:
        response = client.post('/taste/genre-preference', data={'family': 'techno', 'choice': position})
        assert response.status_code == 200
        assert f'value="{position}"' in response.text
        assert store.rec_model.get_weights(now=1)[axis] == pytest.approx(expected)
    assert store.rec_model.weight_records()[axis]['weight'] == baseline


def test_taste_reset_param_restores_default(store):
    c = _client(store)
    rec_params.set_param(store, "comfort_min_plays", 3)
    assert c.post("/taste/reset-param", data={"name": "comfort_min_plays"}).status_code == 200
    assert rec_params.get_param(store, "comfort_min_plays") == 4


def test_taste_reset_all_clears_weights_and_params(store):
    c = _client(store)
    store.rec_model.set_weight("lane:deep_cut", 0.5)
    rec_params.set_param(store, "comfort_min_plays", 3)
    assert c.post("/taste/reset-all").status_code == 200
    assert store.rec_model.get_weights() == {}
    assert rec_params.get_param(store, "comfort_min_plays") == 4


def test_recommendation_controls_are_all_available_and_rendered_once(
        duration_store, native_sql_calls, without_query_timing):
    store = duration_store
    returning_listener(store, 'mixes')

    class RecommendationPanel(HTMLParser):
        def __init__(self):
            super().__init__()
            self.details = []
            self.features = []
            self.ids = []

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == "details":
                self.details.append(attrs)
            if tag == "section" and attrs.get("class") == "taste-feature-section":
                self.features.append(attrs)
            if tag == "input":
                self.ids.append(attrs.get("id"))

    client = _client(store)
    for query in ["", "?radio=false", "?radio=0", "?radio=true", "?radio=1"]:
        panel = RecommendationPanel()
        html = client.get("/taste/panels/settings" + query).text
        panel.feed(html)
        assert panel.details == []
        assert [section['id'] for section in panel.features if section['id'].startswith('taste-feature-')] == [f'taste-feature-{key}' for key in (
            'album-menus', 'home', 'discovery', 'preferences', 'artists', 'clusters', 'ranking', 'cleanup')]
        assert all(f.get("role") == "tabpanel" and f.get("aria-labelledby") == f'{f["id"]}-tab'
                   for f in panel.features)
        for p in rec_params.PARAMS:
            if p.group == "discovery" or p.name in rec_params.SEMANTIC_PARAMS:
                expected = 0 if p.name.startswith("radio_") or p.name in rec_params.LEGACY_MODE_PARAMS else 1
                assert panel.ids.count(f"param-{p.name}") == expected, p.name
        assert 'id="param-radio_' not in html.lower()
        assert 'taste-home-format' not in html
        assert 'Start Home with' not in html
        assert 'hx-get="/taste/panels/settings"' in client.get("/taste" + query).text


def test_first_change_saves_recovery_point_and_later_changes_keep_it(
        store, native_sql_calls, without_query_timing, checkpoint_controls):
    client = _client(store)
    seed_publication_subjects(store, [dict(key='song|artist', video_id='checkpoint-song',
        title='Song', artist='Artist', duration_s=200)])
    store.rec_model.set_weight("genre:rock", 0, lo=0, now=-1000)
    store.rec_model.set_weight("era:1990s", 1.7, now=-500)
    original_weights = store.rec_model.weight_records()
    rec_params.set_param(store, "breadth_bias", -0.25)
    rec_params.set_param(store, "source_w_play", 0.12)
    store.settings.set_setting("unrelated_setting", "keep me")
    assert "automatically saves" in client.get("/taste/checkpoint").text

    client.post("/taste/param", data={"name": "breadth_bias", "value": "0.8"})
    client.post("/taste/weight", data={"axis": "genre:rock", "weight": "1.5"})
    client.post("/taste/weight", data={"axis": "genre:jazz", "weight": "0"})
    client.post("/taste/param", data={"name": "comfort_min_plays", "value": "12"})
    client.post("/taste/param", data={"name": "source_w_play", "value": "0.2"})
    store.rec_model.record_feedback("for_you", "song|artist", "dismiss", now=1)
    store.rec_model.replace_rec_vectors([("song|artist", np.array([1., 0.], dtype=np.float32).tobytes())])

    assert client.post("/taste/checkpoint/restore").headers["HX-Refresh"] == "true"
    assert rec_params.get_param(store, "breadth_bias") == -0.25
    assert rec_params.get_param(store, "source_w_play") == 0.12
    assert store.settings.get_setting("rec_param:comfort_min_plays") is None
    assert store.rec_model.weight_records() == original_weights  # includes zero and original fade timestamps
    assert store.settings.get_setting("unrelated_setting") == "keep me"
    assert store.rec_model.suppressed_keys("for_you", now=1) == {"song|artist"}
    assert store.rec_model.rec_vectors_count() == 1
    # Reopening the page/app does not discard the checkpoint.
    assert "Settings backup saved" in _client(store).get("/taste/checkpoint").text


def test_checkpoint_can_be_replaced_and_survives_reset_all(store):
    client = _client(store)
    client.post("/taste/param", data={"name": "breadth_bias", "value": "0.5"})
    assert client.post("/taste/checkpoint").status_code == 200
    client.post("/taste/reset-all")
    assert rec_params.get_param(store, "breadth_bias") == 0
    client.post("/taste/checkpoint/restore")
    assert rec_params.get_param(store, "breadth_bias") == 0.5


def test_reset_all_itself_saves_a_recovery_point(store):
    client = _client(store)
    store.rec_model.set_weight("artist:someone", 1.6, now=None)
    rec_params.set_param(store, "comfort_min_plays", 9)
    client.post("/taste/reset-all")
    client.post("/taste/checkpoint/restore")
    assert rec_params.get_param(store, "comfort_min_plays") == 9
    assert store.rec_model.weight_records()["artist:someone"]["weight"] == 1.6


