"""#88 The taste-model transparency payload: the per-facet multiplier chain (PERMANENT x TRANSIENT),
the modes axis at the three timescales it exists on (NOW / SESSION / PERMANENT), and the embedding
axis at the two it exists on (SESSION / TRANSIENT).
"""
import numpy as np
from unittest.mock import MagicMock, Mock
from tests.derived_rating_support import seed_dislike, seed_like
import pytest

from tests.conftest import seed_catalog_track
from tests.group_support import publish_keyed
from tests.repository_mock_support import no_database, repository_store, transient_repository_store
from yt_playlist.library import listening_composition as layers
from yt_playlist.rec import embedding_vectors as embed, graduation, rec_params, scoring, taste_display, taste_viz, transient
from yt_playlist.rec.layers import LayerPlays


@pytest.fixture
def learning_store(no_database):
    return transient_repository_store(
        rec_signals={'theme_rows': [], 'recent_graduations': []},
        rec_model={'weight_records': {}}, rec_query={'tracks_by_keys': {}},
        modes={'choice_learning_rows': []},
    )


@pytest.fixture
def transparency_store(no_database):
    conn = Mock()
    cursor = MagicMock()
    cursor.fetchall.return_value = []
    conn.execute.return_value = cursor
    return transient_repository_store(
        rec_signals={'theme_rows': []},
        rec_model={'weight_records': {}, 'get_rec_vectors': []},
        rec_query={'genre_play_distribution': {}, 'era_play_distribution': {}},
        rec_proposals={'group_checkpoint': None},
        charts={'top_artist_shares': []},
        modes={'list_modes': []},
        values={'conn': conn},
    )


def _install_now_modes(store):
    """Two orthogonal active taste modes in a 2-D content space (mirrors test_now_layer.py)."""
    store.modes.replace_modes([
        {"mode_id": 1, "label": "Warehouse techno", "families": [["techno", 1]],
         "centroid": np.array([1.0, 0.0], dtype=np.float32), "size": 60, "rep_keys": []},
        {"mode_id": 2, "label": "Chill acoustic", "families": [["folk", 1]],
         "centroid": np.array([0.0, 1.0], dtype=np.float32), "size": 20, "rep_keys": []},
    ], retired_ids=[], now=1.0)


def _install_now_content_vectors(store, monkeypatch, keys, V):
    V = V / np.linalg.norm(V, axis=1, keepdims=True)
    idx = {k: i for i, k in enumerate(keys)}
    monkeypatch.setattr(embed, "load_content_vectors", lambda s, **kw: (keys, V, idx))
    return V, idx


def _install_listening_groups(store, techno=(), folk=()):
    groups = [(genre, [*keys, *(f'{genre}-{i}' for i in range(size - len(keys)))], character)
              for genre, keys, size, character in [('Techno', techno, 60, .9), ('Folk', folk, 20, .1)]]
    for genre, keys, _character in groups:
        for key in keys:
            seed_catalog_track(store, key, key, key, video_id=f'v-{key}', genre=genre)
    publish_keyed(store, groups)
    return {group['name']: group['group_id'] for group in store.taste_groups.head()['groups']}


def _jazz_inputs(store):
    store.rec_query.genre_play_distribution.return_value = {'Jazz': 2}
    store.rec_query.track_genres.return_value = {'song|band': 'Jazz'}
    store.rec_query.track_artists.return_value = {'song|band': 'Band'}
    store.genres.feature_axes.return_value = {'Jazz': ('jazz', None)}
    store.history.listening_window_plays.return_value = [{'identity_key': 'song|band', 'played_at': 1.}]


def test_learning_progress_groups_all_evidence_without_reinterpreting_genres(learning_store):
    store = learning_store
    store.rec_signals.theme_rows.return_value = [
        {'facet': f'artist:Artist {i:02}', 'score': .1 + i * .01, 'updated_at': 1.}
        for i in range(15)] + [
        {'facet': 'artist:AC:DC', 'score': -.9, 'updated_at': 1.},
        {'facet': 'genre:other:alternative metal', 'score': .6, 'updated_at': 1.},
        {'facet': 'era:1990', 'score': 1.8, 'updated_at': 1.},
    ]
    data = taste_viz.learning_progress(store, 1.0)
    artists, genres, eras = data["groups"]
    assert len(artists["rows"]) == 16  # pagination must not discard the rest
    assert artists["rows"][0] == {"facet": "artist:AC:DC", "name": "AC:DC",
                                  "score": -.9, "direction": "reduction", "updated_at": 1.0,
                                  "reason": "Earlier listening and choices leaned toward less of this music (-0.9). At least 1.2 was needed for a saved change."}
    assert genres["rows"][0]["name"] == "alternative metal"
    assert genres["rows"][0]["facet"] == "genre:other:alternative metal"
    assert genres["rows"][0]["score"] == .6
    assert eras["rows"][0]["name"] == "1990s"
    assert eras["rows"][0]["score"] == 1.8
    # Accumulated learning evidence stays put as recent influence fades.
    assert taste_viz.learning_progress(store, 100_000_000)["groups"] == data["groups"]


@pytest.mark.parametrize("axis", ["artist", "genre", "era"])
def test_learning_progress_orders_by_latest_evidence_not_strength(learning_store, axis):
    store = learning_store
    entries = [{'facet': f'{axis}:{name}', 'score': score, 'updated_at': at}
               for name, score, at in (("Strong boost", .9, 10), ("Strong reduction", -.9, 20),
                                      ("Small boost", .1, 30), ("Small reduction", -.1, 40),
                                      ("Epoch", .3, 0))]
    store.rec_signals.theme_rows.return_value = entries

    def rows():
        return next(group["rows"] for group in taste_viz.learning_progress(store, 100)["groups"]
                    if group["axis"] == axis)

    assert [row["name"] for row in rows()] == ["Small reduction", "Small boost", "Strong reduction",
                                               "Strong boost", "Epoch"]
    assert [row["updated_at"] for row in rows()] == [40, 30, 20, 10, 0]
    store.rec_signals.theme_rows.return_value = [
        {**entry, 'score': .901, 'updated_at': 50} if entry['facet'] == f'{axis}:Strong boost'
        else entry for entry in entries]
    assert rows()[0]["name"] == "Strong boost"
    assert rows()[0]["updated_at"] == 50


def test_learning_activity_groups_real_inputs_and_uses_configured_half_lives(learning_store):
    store = learning_store
    store.settings.get_setting.side_effect = {
        rec_params.SETTING_PREFIX + 'play_halflife_d': '7'}.get
    day = 86400
    now = 100 * day
    store.history.listening_window_plays.return_value = [
        {"identity_key": "old|band", "played_at": now - 21 * day},
        {"identity_key": "new|band", "played_at": now - 7 * day},
    ]
    data = taste_viz.learning_progress(store, now)
    assert [row["title"] for row in data["activity"]] == ["Plays", "Likes", "More/less requests", "Skips"]
    play = data["activity"][0]
    assert play["half_days"] == 7
    assert play["remaining"] == pytest.approx((.5 + .125) / 2)
    assert play["trend"][0] == 0
    assert play["trend"][-8] > play["trend"][-9]  # the newer play enters the history
    assert play["trend"][-8] == pytest.approx(2 * play["trend"][-1])
    assert [event["keys"] for event in data["events"]] == [["new|band"], ["old|band"]]
    assert all(row["count"] == 0 for row in data["activity"][1:])
    assert all(not group["rows"] for group in data["groups"])


def test_retained_support_dial_continues_after_a_saved_weight_qualifies():
    entries = [dict(facet=f"artist:{name}", score=support, days=days, deliberate_days=1,
                    last_day="2026-11-24", weight=weight)
               for name, support, days, weight in (("Early", 1.5, 3, 1.22),
                                                   ("More evidence", 6., 8, 1.48))]
    reading = taste_display.learning_progress(threshold=1.2, entries=entries, choices=[],
        weight_sources={"lanes": []}, changes=[], dated=True)
    rows = reading["groups"][0]["rows"]
    assert reading["support_capacity"] == 16
    assert {row["name"]: row["support_percent"] for row in rows} == {
        "Early": pytest.approx(9.375), "More evidence": pytest.approx(37.5)}


def test_lasting_preference_explains_listening_choices_and_saved_direction():
    entries = [
        dict(facet="artist:More", score=1.5, days=3, deliberate_days=1,
             direction=1, opposing_days=0, last_day="2026-11-23", weight=1.22),
        dict(facet="artist:Less", score=1.75, days=3, deliberate_days=1,
             direction=-1, opposing_days=1, last_day="2026-11-22", weight=.78),
        dict(facet="artist:Pending", score=.5, days=2, deliberate_days=0,
             direction=1, opposing_days=0, last_day="2026-11-24", weight=1.),
    ]
    reading = taste_display.learning_progress(threshold=1.2, entries=entries, choices=[],
        weight_sources={"lanes": []}, changes=[], dated=True)
    rows = {row["name"]: row for row in reading["groups"][0]["rows"]}

    assert list(rows) == ["Pending", "More", "Less"]
    assert [row["direction"] for row in rows.values()] == ["boost", "boost", "reduction"]
    assert reading["choices"]["total"] == 0
    assert "2 separate days" in rows["Pending"]["reason"]
    assert "0 included a like" in rows["Pending"]["reason"]
    assert "these days add up to 0.5 toward more of this music" in rows["Pending"]["reason"]
    assert "a play adds 0.25, a first choice adds 0.5" in rows["Pending"]["reason"]
    assert "another 1 from listening or choices" in rows["Pending"]["reason"]
    assert "To change recommendations, this activity still needs" in rows["Pending"]["reason"]
    assert "1 included a like" in rows["More"]["reason"]
    assert rows["More"]["reason"].startswith("Recommendations currently favor more of this music at ×1.22")
    assert "favored less of this music" in rows["Less"]["reason"]
    assert rows["Less"]["reason"].startswith("Recommendations currently favor less of this music at ×0.78")
    assert "Conflicting choices offset each other" in rows["Less"]["reason"]


def test_saved_preference_remains_clear_when_retained_activity_is_low():
    entry = dict(facet="artist:Still favored", score=1., days=1, deliberate_days=1,
                 direction=1, opposing_days=0, last_day="2026-11-24", weight=1.34)
    reading = taste_display.learning_progress(threshold=1.2, entries=[entry], choices=[],
        weight_sources={"lanes": []}, changes=[], dated=True)
    reason = reading["groups"][0]["rows"][0]["reason"]
    assert reason.startswith("Recommendations currently favor more of this music at ×1.34")
    assert "still applies even though less of its supporting activity remains" in reason
    assert "this activity still needs" not in reason


def test_other_learning_shows_choices_faded_sources_and_completed_steps(store):
    _install_now_modes(store)
    store.modes.log_impressions(1, [("a", 1), ("b", 2)], 10)
    store.modes.log_pick(1, 2, 20)
    store.rec_model.set_weight("lane:deep_cut", 2, now=100)
    graduation.graduate_facet(store, "genre:other:alternative metal", 2, 40, source_label="like")
    graduation.graduate_facet(store, "era:1990", -2, 30, source_label="dislike")
    graduation.graduate_facet(store, "artist:Unfinished", .01, 50)
    now = 100 + rec_params.get_param(store, "weight_revert_halflife_d") * 86400
    data = taste_viz.learning_progress(store, now)
    assert data["choices"]["picked"] == 1 and data["choices"]["offered"] == 2
    assert [row["mode_id"] for row in data["choices"]["rows"]] == [2, 1]
    source = data["source_weights"]["lanes"][0]
    assert source["name"] == "deep_cut" and source["updated_at"] == 100
    assert source["saved_weight"] == 2 and source["weight"] == pytest.approx(1.5)
    assert [row["updated_at"] for row in data["changes"]] == [40, 30]
    assert [(row["name"], row["direction"], row["source"]) for row in data["changes"]] == [
        ("Alternative Metal", "boost", "Likes"), ("1990s", "reduction", "Dislikes")]
    assert data["changes"][0]["new_weight"] == rec_params.get_param(store, "graduate_up")


def test_overview_reports_recent_shifts_against_library_not_a_second_library_portrait(store):
    keys = ["techno|artist", "folk1|artist", "folk2|artist"]
    _install_listening_groups(store, keys[:1], keys[1:])
    iid = store.accounts.upsert_account("main", None, True)
    store.history.import_play_events(iid, [(key, f"v-{key}", 1000.0) for key in keys])
    recent = taste_viz.overview(store, 1000.0)["recent"]
    by_label = {row["label"]: row for row in recent["shifts"]}
    acoustic, techno = by_label["Folk"], by_label["Techno"]
    assert acoustic["library"] == pytest.approx(.25)
    assert acoustic["recent"] == pytest.approx(2 / 3)
    assert acoustic["delta"] == pytest.approx(2 / 3 - .25)
    assert techno["library"] == pytest.approx(.75)
    assert techno["recent"] == pytest.approx(1 / 3)
    assert recent["n"] == 3


def test_overview_includes_week_old_feedback_without_turning_radio_plays_into_learning(store, monkeypatch):
    now = 20 * 86400.0 + 3600
    _install_now_modes(store)
    keys = ["radio1|artist", "radio2|artist", "radio3|artist"]
    _install_now_content_vectors(store, monkeypatch, keys, np.ones((3, 2), dtype=np.float32))
    iid = store.accounts.upsert_account("main", None, True)
    from yt_playlist.repos import radio_provenance
    with store._lock, store.conn:
        radio_provenance.remember(store.conn, 'radio', iid)
    for i, key in enumerate(keys):
        store.history.record_play_event(iid, key, f"v{i}", now - 60,
                                        playlist_ytm_id="radio", source_timezone="UTC")
    seed_like(store, keys[0], now - 6 * 86400, provenance="action")
    seed_like(store, keys[1], now - 2 * 86400, provenance="sync")
    seed_dislike(store, keys[2], now + 86400, now - 3 * 86400)
    graduation.graduate_facet(store, "genre:other:alternative metal", 2,
                             now - 2 * 86400, source_label="like")

    recent = taste_viz.overview(store, now)["recent"]

    learning = taste_viz.learning_progress(store, now)
    assert next(row for row in learning["activity"] if row["key"] == "like")["count"] == 1
    assert any(event["kind"] == "like" and event["keys"] == [keys[0]] for event in learning["events"])
    assert store.rec_model.like_provenance(keys[1]) == "sync"
    assert recent["coverage"]["tracks"] == 3
    assert recent["coverage"]["eligible_tracks"] == 0
    assert recent["shifts"] == []
    assert [(r["name"], r["direction"]) for r in recent["changes"]] == [
        ("Alternative Metal", "boost")]
    assert layers.session_mode_mix(store, now)[0] is None
    assert transient.evidence_plays(store) == []


def test_listening_comparison_counts_observed_tracks_independently_of_mapping(store):
    iid = store.accounts.upsert_account("main", None, True)
    for key, video, at, playlist in (("shared|artist", "v1", 10, "radio"),
                                    ("other|artist", "v2", 11, "radio"),
                                    ("shared|artist", "v1", 14, "chosen"),
                                    ("unmapped|artist", "v3", 20, None),
                                    ("future|artist", "v4", 21, None)):
        store.history.record_play_event(iid, key, video, at, playlist_ytm_id=playlist,
                                        source_timezone="UTC")

    coverage = store.history.listening_comparison_coverage(10, 20, exclude_list_ids=["radio"])

    assert coverage["tracks"] == 3
    assert coverage["eligible_tracks"] == 2
    assert store.rec_model.rec_content_vectors_count() == 0


def test_recent_saved_changes_filters_time_before_limiting(store):
    for at, axis in ((9, "artist:Old"), (10, "artist:Start"), (15, "era:1990"),
                     (19, "genre:other:metal"), (20, "artist:Latest"), (21, "artist:Future")):
        store.rec_signals.log_graduation(axis, "like", 2, 1.1, 1.1, at)
    rows = store.rec_signals.recent_graduations(limit=3, since=10, until=20)
    assert [r["axis"] for r in rows] == ["artist:Latest", "genre:other:metal", "era:1990"]


def test_overview_keeps_decreases_when_newer_changes_are_all_increases(store):
    now = 20 * 86400.
    for at, axis, factor in [(now - 8 * 86400, 'artist:Old decrease', .8),
                             (now - 6 * 86400, 'artist:Less often', .9),
                             (now + 1, 'artist:Future decrease', .8),
                             (now - 1, 'artist:Unchanged', 1.)]:
        store.rec_signals.log_graduation(axis, 'dated-support', 2, factor, factor, at)
    for index in range(5):
        store.rec_signals.log_graduation(f'artist:Boost {index}', 'dated-support', 2, 1.1, 1.1, now)

    changes = taste_viz.overview(store, now)['recent']['changes']

    assert [(row['name'], row['direction']) for row in changes] == [
        ('Boost 4', 'boost'), ('Boost 3', 'boost'), ('Boost 2', 'boost'), ('Less often', 'reduction')]
    assert changes[-1]['previous_weight'] == pytest.approx(1.)
    assert changes[-1]['change_percent'] == pytest.approx(-10.)


def test_overview_formats_small_group_shares_without_recasing_artists():
    modes = [{'mode_id': i, 'label': label, 'size': size} for i, (label, size) in enumerate([
        ('trance (Ritmo)', 1), ('Electronic & Synth (PrototypeRaptor)', 1),
        ('Instrumental electronic (LTN)', 1), ('Unplayed', 3997)])]

    shifts = taste_display.overview({'families': {}}, modes=modes,
        shares={0: .5, 1: .25, 2: .25}, n=4, current_modes=modes,
        coverage={}, changes=[])['recent']['shifts']

    assert [row['label'] for row in shifts] == [
        'Trance (Ritmo)', 'Electronic & Synth (PrototypeRaptor)', 'Instrumental Electronic (LTN)']
    assert [row['library_label'] for row in shifts] == ['0.03%'] * 3
    assert [row['recent_label'] for row in shifts] == ['50%', '25%', '25%']
    modes[-1]['size'] = 99997
    shifts = taste_display.overview({'families': {}}, modes=modes,
        shares={0: 1.}, n=1, current_modes=modes, coverage={}, changes=[])['recent']['shifts']
    assert shifts[0]['library_label'] == '<0.01%'


@pytest.mark.parametrize('stored,displayed', [
    ('alternative rock (Glass Beams)', 'Alternative Rock (Glass Beams)'),
    ('trance (Orkidea & LTN)', 'Trance (Orkidea & LTN)'),
    ('electronic / alternative rock', 'Electronic / Alternative Rock'),
    ('dance (Jacob Tillberg & R3set)', 'Dance (Jacob Tillberg & R3set)'),
    ('idm (deadmau5 & LTN)', 'IDM (deadmau5 & LTN)'),
])
def test_shared_group_label_preserves_artist_cues_and_genre_acronyms(stored, displayed):
    assert taste_display.group_label(stored) == displayed


@pytest.mark.parametrize('source,factor,weight,before,percent', [
    ('dated-support', 1.05, 1.575, 1.5, 5.),
    ('dated-support', .8, 1.2, 1.5, -20.),
    ('dated-support', 1., 1.5, 1.5, 0.),
    ('dated-support', 0., 0., None, None),
    # These older records contain a requested nudge, not its applied size.
    ('like', 1.1, 2., None, None),
    ('like', 1.1, 0., None, None),
])
def test_saved_preference_change_only_reconstructs_a_recorded_applied_ratio(source, factor, weight, before, percent):
    from yt_playlist.rec.taste_display import _graduation_change

    change = _graduation_change({'id': 1, 'axis': 'genre:other:house', 'source': source,
        'factor': factor, 'new_weight': weight, 'score': 3.5, 'created_at': 1000.})

    assert change['previous_weight'] == (None if before is None else pytest.approx(before))
    assert change['change_percent'] == (None if percent is None else pytest.approx(percent))
    assert change['new_weight'] == weight


@pytest.mark.parametrize('axis,expected', [
    ('genre:idm', 'IDM'), ('genre:other:edm', 'EDM'),
    ('genre:r&b', 'R&B'), ('group:1', 'IDM (PrototypeRaptor)')])
def test_saved_change_uses_canonical_genre_spelling(axis, expected):
    change = taste_display._graduation_change({'id': 1, 'axis': axis, 'source': 'dated-support',
        'factor': .997, 'new_weight': 1.57, 'score': 3., 'created_at': 1000.},
        {'1': 'Idm (PrototypeRaptor)'})
    assert change['name'] == expected


@pytest.mark.parametrize('factor,weight', [(.997, 1.57), (1.0003, 1.57), (.999999, 1.57)])
def test_small_weight_change_remains_visible_after_formatting(factor, weight):
    change = taste_display._graduation_change({'id': 1, 'axis': 'genre:indie rock', 'source': 'dated-support',
        'factor': factor, 'new_weight': weight, 'score': 3., 'created_at': 1000.})
    before, after = (float(change[key].removesuffix('×'))
                     for key in ('previous_weight_label', 'new_weight_label'))
    assert (before > after) if factor < 1 else (before < after)


def test_viz_reflects_param_overrides(transparency_store):
    store = transparency_store
    # #85: stale_decay_halflife_d and the "freshness" payload key are gone (no sync-staleness relax
    # any more); the equivalent per-source override now shows up in sources.halflife_days.
    store.settings.get_setting.side_effect = {
        rec_params.SETTING_PREFIX + 'mood_halflife_d': '10'}.get
    payload = taste_viz.model_transparency(store, now=1000.0)
    assert payload["sources"]["halflife_days"]["mood"] == 10


# ── The facet axes: PERMANENT x TRANSIENT = EFFECTIVE ───────────────────────

def test_chain_multiplies_permanent_by_standing_by_transient(transparency_store):
    store = transparency_store
    _jazz_inputs(store)
    store.rec_model.baseline_weights.return_value = {'genre:jazz': 1.5}
    store.rec_model.get_leans.return_value = {'genre:jazz': 1.2}
    payload = taste_viz.model_transparency(store, now=1000.0)
    jazz = next(r for r in payload["genres"] if r["name"] == "jazz")
    assert jazz["permanent_weight"] == pytest.approx(1.5)
    assert jazz["standing_lean"] == pytest.approx(1.2)
    assert jazz["lasting"] == pytest.approx(1.5 * 1.2)
    assert jazz["effective"] == pytest.approx(1.5 * 1.2 * jazz["transient_mult"])


def test_effective_equals_the_multiplier_scoring_actually_applies(transparency_store):
    """The whole point of the card: `effective` must be the number `scoring._axis_mult` composes, not
    a re-clamped lookalike. A weight above the genre band would previously be shown clamped here and
    applied unclamped there."""
    store = transparency_store
    _jazz_inputs(store)
    store.rec_model.get_weights.return_value = {'genre:jazz': 1.9}
    store.rec_model.baseline_weights.return_value = {'genre:jazz': 1.9}
    store.rec_model.get_leans.return_value = {'genre:jazz': 1.4}
    now = 1000.0

    row = next(r for r in taste_viz.model_transparency(store, now=now)["genres"] if r["name"] == "jazz")

    weights = store.rec_model.get_weights(now=now, revert_halflife_d=rec_params.get_param(store, "weight_revert_halflife_d"))
    gw = {a[len("genre:"):]: v for a, v in weights.items() if a.startswith("genre:")}
    fparams = (rec_params.get_param(store, "facet_gain"),
               rec_params.get_param(store, "facet_mult_min"),
               rec_params.get_param(store, "facet_mult_max"))
    expected = scoring._axis_mult(gw, "genre", "jazz", store.rec_model.get_leans(),
                                  transient.facet_leans(store, now), fparams)
    assert row["effective"] == pytest.approx(expected)


def test_transient_multiplier_reflects_a_recent_play(transparency_store):
    """A recent play pushes its genre's transient lean positive, so the TRANSIENT rose has a shape
    while PERMANENT stays neutral. This is the contrast the card exists to draw."""
    store = transparency_store
    _jazz_inputs(store)
    row = next(r for r in taste_viz.model_transparency(store, now=1.0)["genres"] if r["name"] == "jazz")
    assert row["transient_lean"] > 0
    assert row["transient_mult"] > 1.0
    assert row["lasting"] == pytest.approx(1.0)      # nothing graduated, no slider held
    assert row["effective"] == pytest.approx(row["transient_mult"])


def test_cold_start_is_neutral_everywhere(transparency_store):
    store = transparency_store
    payload = taste_viz.model_transparency(store, now=1000.0)
    assert payload["genres"] == [] and payload["eras"] == [] and payload["artists"] == []
    assert payload["sources"]["plays"] == 0
    assert payload["modes"]["modes"] == []
    assert (payload['modes']['now']['segments'] == payload['modes']['session']['segments']
            == payload['modes']['permanent']['segments'] == [])


@pytest.mark.parametrize("saved", [1.8, 0.4])
def test_lane_provenance_matches_the_served_weight_after_fading(store, saved):
    rec_params.set_param(store, "weight_revert_halflife_d", 30)
    store.rec_model.set_weight("lane:deep_cut", saved, now=1000.0)
    now = 1000.0 + 30 * 86400
    payload = taste_viz.model_transparency(store, now=now)
    lane = next(r for r in payload["lanes"] if r["name"] == "deep_cut")
    served = store.rec_model.get_weights(now=now, revert_halflife_d=30)["lane:deep_cut"]
    assert payload["lane_weight_halflife_days"] == 30
    assert lane["has_record"] is True
    assert lane["saved_weight"] == saved
    assert lane["age_days"] == 30
    assert lane["weight"] == pytest.approx(1 + (saved - 1) / 2)
    assert lane["weight"] == served
    assert lane["fade_delta"] == pytest.approx(served - saved)


def test_lane_provenance_distinguishes_default_from_saved_neutral(transparency_store):
    store = transparency_store
    store.rec_model.get_weights.return_value = {'lane:deep_cut': 1.}
    store.rec_model.weight_records.return_value = {
        'lane:deep_cut': {'weight': 1., 'updated_at': 1.}}
    lanes = {r["name"]: r for r in taste_viz.model_transparency(store, now=1.0)["lanes"]}
    assert lanes["deep_cut"]["has_record"] is True
    assert lanes["rotation"]["has_record"] is False
    assert lanes["rotation"]["saved_weight"] == lanes["rotation"]["weight"] == 1.0
    assert lanes["rotation"]["age_days"] is None


def test_funnel_reports_threshold(transparency_store):
    store = transparency_store
    store.settings.get_setting.side_effect = {
        rec_params.SETTING_PREFIX + 'theme_threshold': '2.4'}.get
    store.rec_signals.theme_rows.return_value = [
        {'facet': 'genre:jazz', 'score': .6, 'updated_at': 1000.}]
    payload = taste_viz.model_transparency(store, now=1000.0)
    row = next(r for r in payload["funnel"] if r["facet"] == "genre:jazz")
    assert row["threshold"] == 2.4
    assert row["frac"] == pytest.approx(.25)


def test_artists_populate_from_play_history(store):
    # Regression: _artist_shares read the wrong dict key, so the Artists panel was always empty.
    iid = store.accounts.upsert_account("main", None, True)
    store.tracks.upsert_track("va", "ASong", "Alice", None, None)
    store.tracks.upsert_track("vb", "BSong", "Bob", None, None)
    day = 86400.0
    for ts in (day, 2 * day, 3 * day):
        store.history.record_history_plays(iid, ts, ["asong|alice"], source_timezone="UTC")
    store.history.record_history_plays(iid, 4 * day, ["bsong|bob"], source_timezone="UTC")
    arts = {r["name"]: r for r in taste_viz.model_transparency(store, now=5 * day)["artists"]}
    assert "Alice" in arts and "Bob" in arts
    assert arts["Alice"]["share"] > arts["Bob"]["share"]
    assert abs(arts["Alice"]["share"] + arts["Bob"]["share"] - 1.0) < 1e-9


def test_artist_shares_normalize_over_all_artists(store):
    # Shares must be normalized over ALL artists (like genres), not just the displayed top-N, so the
    # Artists card's "what you play" bars are on the same footing as the genre rose's.
    iid = store.accounts.upsert_account("main", None, True)
    for i in range(13):
        store.tracks.upsert_track(f"v{i}", f"Song{i}", f"Art{i}", None, None)
        store.history.record_history_plays(iid, 86400.0 + i * 60, [f"song{i}|art{i}"], source_timezone="UTC")
    shares = dict(taste_viz._artist_shares(store, top=12))
    assert len(shares) == 12                                  # displays the top 12
    # each is 1/13 (normalized over all 13), so the 12 shown sum to 12/13, NOT 1.0
    assert abs(sum(shares.values()) - 12 / 13) < 1e-6


# ── The modes axis: NOW / SESSION / PERMANENT ───────────────────────────────

def test_group_layers_three_ribbons_share_colors_for_the_same_group(store):
    # NOW, SESSION and PERMANENT all read shares over the SAME active-mode list, so a given mode_id
    # must carry the SAME color_idx in all three ribbons - that is what makes them stack visually.
    keys = ["a1", "a2", "b1"]
    groups = _install_listening_groups(store, keys[:2], keys[2:])
    techno, folk = groups['Techno'], groups['Folk']
    iid = store.accounts.upsert_account("main", None, True)
    now = 100_000.0
    # All three plays at age 0 -> decay_weight(0, ...) == 1.0 exactly, so SESSION's decay-weighted
    # shares land on the exact same 2/3, 1/3 split as NOW's plain-count posterior.
    for k in keys:
        store.history.record_play_event(iid, k, f'v-{k}', now)

    ml = taste_viz.model_transparency(store, now=now)["modes"]
    assert {m["mode_id"] for m in ml["modes"]} == {techno, folk}

    by_layer = {}
    for layer in ("now", "session", "permanent"):
        by_layer[layer] = {s["mode_id"]: s for s in ml[layer]["segments"]}

    assert ml["now"]["n"] == 3 and ml["session"]["n"] == 3
    for layer in ("now", "session"):
        assert by_layer[layer][techno]["share"] == pytest.approx(2 / 3, abs=1e-6)
        assert by_layer[layer][folk]["share"] == pytest.approx(1 / 3, abs=1e-6)
    assert by_layer["now"][techno]["label"] == "Techno"

    # PERMANENT is each mode's share of the clustered library, by size (60 and 20 -> 0.75 / 0.25).
    assert by_layer["permanent"][techno]["share"] == pytest.approx(0.75)
    assert by_layer["permanent"][folk]["share"] == pytest.approx(0.25)
    assert ml["permanent"]["n"] == 80

    # The color-consistency guarantee: same mode_id -> same color_idx in every ribbon.
    for identity in (techno, folk):
        assert len({by_layer[layer][identity]["color_idx"] for layer in by_layer}) == 1

    assert ml["session"]["halflife_h"] == rec_params.get_param(store, "session_halflife_h")
    assert ml["min_events"] == int(rec_params.get_param(store, "now_min_events"))
    assert ml["evidence"]["now"]["total"] == 3
    assert ml["evidence"]["now"]["mapped"] == 3
    assert ml["evidence"]["now"]["coverage"] == pytest.approx(1.0)


def test_group_evidence_reports_unmapped_realtime_plays(store):
    _install_listening_groups(store, ['mapped'])
    iid = store.accounts.upsert_account("main", None, True)
    store.history.record_play_event(iid, 'mapped', 'v-mapped', 1000.)
    store.history.record_play_event(iid, 'unmapped', 'v2', 1000.)

    evidence = taste_viz.model_transparency(store, now=1000.0)["modes"]["evidence"]

    assert evidence["now"] == {"total": 2, "mapped": 1, "coverage": 0.5}
    assert evidence["session"]["mapped"] == 1


def test_today_preserves_absolute_listening_decay_alongside_relative_group_share(store):
    keys = ["a1", "a2", "b1", "b2"]
    _install_listening_groups(store, keys[:2], keys[2:])
    account = store.accounts.upsert_account("main", None, True)
    rec_params.set_param(store, "session_halflife_h", 2.5)
    rec_params.set_param(store, "now_min_events", 2)
    now = 100_000.
    for key in keys[:2]:
        store.history.record_play_event(account, key, f"v-{key}", now - 9000, source_timezone="UTC")
    for key in keys[2:]:
        store.history.record_play_event(account, key, f"v-{key}", now, source_timezone="UTC")

    modes = taste_viz.mode_layers(store, now)
    current, = modes["now"]["segments"]
    assert current["tracks"] == 2
    assert current["label"] == "Folk"
    today = {part["label"]: part for part in modes["session"]["segments"]}
    assert today["Techno"]["tracks"] == 2
    assert today["Techno"]["weight"] / today["Techno"]["tracks"] == pytest.approx(.5)
    assert today["Techno"]["share"] == pytest.approx(1 / 3)
    assert today["Folk"]["share"] == pytest.approx(2 / 3)


def test_group_layers_permanent_stands_alone_when_the_fast_layers_are_quiet(store):
    # Groups exist, but no recent plays means NOW and TODAY are below the confidence gate and report
    # nothing, while PERMANENT still describes the durable shape. Quiet is not the same as absent.
    identities = set(_install_listening_groups(store).values())
    ml = taste_viz.model_transparency(store, now=1_000_000.0)["modes"]
    assert ml["now"]["segments"] == [] and ml["session"]["segments"] == []
    assert {s["mode_id"] for s in ml["permanent"]["segments"]} == identities
    assert {m["mode_id"] for m in ml["modes"]} == identities


def test_published_groups_keep_listening_readings_across_content_space_changes(store, monkeypatch):
    keys = ["a", "b", "c"]
    groups = _install_listening_groups(store, keys)
    monkeypatch.setattr(embed, "content_space_id", lambda s, **kw: "new-content-space")
    iid = store.accounts.upsert_account("main", None, True)
    for key in keys:
        store.history.record_play_event(iid, key, f"v-{key}", 1000.0)

    ml = taste_viz.mode_layers(store, now=1000.0)

    assert ml["styles_current"]
    assert ml["permanent"]["n"] == 80
    assert len(ml["permanent"]["segments"]) == 2
    assert ml["evidence"]["session"]["mapped"] == 3
    for layer in ('now', 'session'):
        active, = ml[layer]['segments']
        assert active['mode_id'] == groups['Techno'] and active['share'] == 1


def test_generation_examples_read_prepared_pools_and_filter_hidden_tracks(store):
    from tests.recommendation_support import publish_bundles, seed_bundle_subjects
    bundles = {"all": {"wheelhouse": [
        {"key": "hidden|artist", "title": "Hidden", "artist": "Artist"},
        {"key": "shown|artist", "title": "Shown", "artist": "Artist"},
    ]}}
    seed_bundle_subjects(store,bundles)
    publish_bundles(store,bundles,now=1.0)
    store.rec_model.record_feedback("for_you", "hidden|artist", "dismiss", now=1.0)
    rec_params.set_param(store, "modes_artist_cap", 3)

    data = taste_viz.generated_playlists(store, now=2.0)

    assert data["examples"]["wheelhouse"]["title"] == "Shown"
    assert data["examples"]["fresh"] is None
    assert data["artist_cap"] == 3
    assert not data["taste_rank_ready"]


# ── The embedding axis: SESSION / TRANSIENT ─────────────────────────────────

def test_centroid_tilt_quiet_on_cold_store(transparency_store):
    store = transparency_store
    panel = taste_viz.centroid_tilt_panel(store, now=1000.0)
    assert panel["families"] == []
    assert panel["has_session"] is False and panel["has_transient"] is False
    assert panel["horizon_days"] == rec_params.get_param(store, "recent_horizon_days")


def _install_tilt_space(store, monkeypatch, session, transient_dir):
    """A 2-D collaborative space with two single-track genre families on the axes, so a family's
    centroid IS the axis and a projection reads off directly."""
    keys = ["t|techno", "j|jazz"]
    V = np.array([[1.0, 0.0], [0.0, 1.0]], dtype=np.float64)
    idx = {k: i for i, k in enumerate(keys)}
    monkeypatch.setattr(taste_viz.vectors, "load_vectors", lambda s: (keys, V, idx))
    store.rec_query.track_genres.return_value = {'t|techno': 'Techno', 'j|jazz': 'Jazz'}
    store.genres.feature_axes.return_value = {'Techno': ('techno', None), 'Jazz': ('jazz', None)}
    monkeypatch.setattr(layers, "layer_plays", lambda *a: LayerPlays({}, {keys[0]: 1000.0}))
    monkeypatch.setattr(transient, "recent_sources", lambda *a: ([], [(keys[1], 1000.0)], [], []))
    monkeypatch.setattr(taste_viz.layers, "session_tilt", lambda *a: session)
    monkeypatch.setattr(taste_viz.transient, "centroid_tilt", lambda *a, **kw: transient_dir)


def test_centroid_tilt_projects_both_layers_onto_the_same_centroids(transparency_store, monkeypatch):
    # Session leans hard toward techno; transient leans toward jazz. Both are cosines against the same
    # family centroids, so the two bars sit on one comparable scale and can visibly disagree.
    store = transparency_store
    _install_tilt_space(store, monkeypatch,
                        session=np.array([1.0, 0.0]), transient_dir=np.array([0.0, 1.0]))
    panel = taste_viz.centroid_tilt_panel(store, now=1000.0)
    assert panel["has_session"] and panel["has_transient"]
    fams = {f["name"]: f for f in panel["families"]}
    assert fams['techno']['session_activity'] == {'played': 1}
    assert fams['techno']['transient_activity'] == {}
    assert fams['jazz']['session_activity'] == {}
    assert fams['jazz']['transient_activity'] == {'played': 1}
    assert fams["techno"]["session"] == pytest.approx(1.0, abs=1e-6)
    assert fams["techno"]["transient"] == pytest.approx(0.0, abs=1e-6)
    assert fams["jazz"]["session"] == pytest.approx(0.0, abs=1e-6)
    assert fams["jazz"]["transient"] == pytest.approx(1.0, abs=1e-6)


def test_centroid_tilt_reports_transient_alone_when_session_is_gated(transparency_store, monkeypatch):
    # A quiet session (below now_min_events) must leave the transient row intact and mark itself
    # absent, rather than suppressing the whole panel.
    store = transparency_store
    _install_tilt_space(store, monkeypatch, session=None, transient_dir=np.array([0.0, 1.0]))
    panel = taste_viz.centroid_tilt_panel(store, now=1000.0)
    assert panel["has_session"] is False and panel["has_transient"] is True
    assert all(f["session"] is None for f in panel["families"])
    assert {f["name"] for f in panel["families"]} == {"techno", "jazz"}


def test_centroid_tilt_display_preserves_fading_magnitude(transparency_store, monkeypatch):
    store = transparency_store
    _install_tilt_space(store, monkeypatch,
                        session=np.array([0.5, 0.0]), transient_dir=np.array([0.0, 0.125]))
    panel = taste_viz.centroid_tilt_panel(store, now=1000)
    fams = {f["name"]: f for f in panel["families"]}
    assert fams["techno"]["session"] == pytest.approx(0.5)
    assert fams["jazz"]["transient"] == pytest.approx(0.125)


@pytest.mark.parametrize('session,recent,extent,positions', [
    ([-.015, .003], [.003, 0.], .02, [(12.5, 57.5), (57.5, 50.)]),
    ([0., 0.], [0., 0.], 1., [(50., 50.), (50., 50.)]),
    (None, [-.000015, .000003], .00002, [(None, 12.5), (None, 57.5)]),
    ([-1., 1.], None, 1., [(0., None), (100., None)]),
])
def test_recent_sound_uses_one_labelled_scale_without_changing_scores(
        transparency_store, monkeypatch, session, recent, extent, positions):
    _install_tilt_space(transparency_store, monkeypatch,
                        session=None if session is None else np.array(session),
                        transient_dir=None if recent is None else np.array(recent))
    panel = taste_viz.centroid_tilt_panel(transparency_store, now=1000.)
    assert panel['scale'] == pytest.approx(extent)
    rows = {row['name']: row for row in panel['families']}
    for index, family in enumerate(('techno', 'jazz')):
        for layer, values, expected_position in zip(
                ('session', 'transient'), (session, recent), positions[index]):
            expected_score = values[index] if values is not None else None
            assert rows[family][layer] == pytest.approx(expected_score)
            assert rows[family][f'{layer}_position'] == pytest.approx(expected_position, abs=1e-6)


def test_now_layer_has_no_embedding_direction(transparency_store, monkeypatch):
    """NOW is categorical over modes by design (layers.py: an hour of plays cannot place a direction
    without whiplash). Pin that the embedding panel never grows a `now` row."""
    store = transparency_store
    _install_tilt_space(store, monkeypatch,
                        session=np.array([1.0, 0.0]), transient_dir=np.array([0.0, 1.0]))
    panel = taste_viz.centroid_tilt_panel(store, now=1000.0)
    assert "now" not in panel
    assert all("now" not in f for f in panel["families"])
    assert not hasattr(layers, "now_tilt")


def test_centroid_tilt_uses_tagged_activity_and_keeps_small_comparisons_in_scale(transparency_store, monkeypatch):
    store = transparency_store
    keys = ['dance|artist', 'comedy1|artist', 'comedy2|artist', 'turkish|artist']
    vectors = np.array([[1, 0], [0, 1], [0, 1], [0, -1]])
    monkeypatch.setattr(taste_viz.vectors, 'load_vectors', lambda _: (keys, vectors, dict(zip(keys, range(len(keys))))))
    store.rec_query.track_genres.return_value = dict(zip(keys, ['Hi-Nrg', 'Comedy', 'Comedy', 'Turkish']))
    store.genres.feature_axes.return_value = {'Hi-Nrg': ('other:hi nrg', None), 'Comedy': ('other:comedy', None),
                                              'Turkish': ('other:turkish', None)}
    monkeypatch.setattr(layers, 'session_tilt', lambda *args: None)
    monkeypatch.setattr(transient, 'centroid_tilt', lambda *args, **kwargs: np.array([.001, .016]))
    monkeypatch.setattr(transient, 'recent_sources', lambda *args: ([], [(keys[0], 900)], [], []))

    panel = taste_viz.centroid_tilt_panel(store, now=1000)

    assert [row['label'] for row in panel['families']] == ['Hi-NRG']
    assert panel['families'][0]['transient'] == pytest.approx(.001)
    assert panel['families'][0]['examples'] == 1
    assert panel['families'][0]['transient_activity'] == {'played': 1}

    monkeypatch.setattr(transient, 'recent_sources', lambda *args: (
        [], [(keys[0], 900), (keys[1], 800)], [(keys[1], 810)], [(keys[3], 870)]))
    panel = taste_viz.centroid_tilt_panel(store, now=1000)
    families = {row['label']: row for row in panel['families']}
    assert families['Comedy']['examples'] == 2
    assert families['Comedy']['transient_activity'] == {'played': 1, 'liked': 1}
    assert families['Turkish']['examples'] == 1
    assert families['Turkish']['transient_activity'] == {'skipped': 1}


# ── Misc ───────────────────────────────────────────────────────────────────

def test_centroid_tilt_includes_genres_with_feedback_and_no_plays(store):
    now = 1000.0
    vectors = []
    for i, genre in enumerate(('Turkish', 'Comedy')):
        video_id = f'feedback-track-{i}'
        track = store.tracks.upsert_track(video_id, genre, 'Artist', None, 180)
        store.tracks.set_track_genre(track, genre)
        key = store.tracks.identity_key_for_video(video_id)
        vectors.append((key, np.eye(2, dtype=np.float32)[i].tobytes()))
    store.rec_model.replace_rec_vectors(vectors)
    turkish, comedy = (key for key, _ in vectors)
    store.rec_model.record_feedback('for_you', turkish, 'less', now=now - 100)
    store.rec_model.record_feedback('for_you', turkish, 'more', now=now - 50)
    store.rec_signals.record_mood([comedy, comedy], -1, now - 30)

    tilt = taste_viz.centroid_tilt_panel(store, now)
    families = {row['label']: row for row in tilt['families']}
    assert families['Turkish']['transient_activity'] == {'More feedback': 1}
    assert families['Turkish']['transient'] > 0
    assert families['Comedy']['transient_activity'] == {'Less like this request': 1}
    assert families['Comedy']['transient'] < 0
    assert not tilt['has_session']


def test_playlist_influence_preserves_whole_blend_and_listening_evidence(store):
    iid = store.accounts.upsert_account("main", None, True)
    vectors, pids = [], []
    for i, (genre, plays) in enumerate((("Techno", 6), ("Jazz", 3), ("Folk", 1), ("Rock", 0))):
        tid = store.tracks.upsert_track(f"blend-{i}", f"Track {i}", "Artist", None, None)
        store.tracks.set_track_genre(tid, genre)
        pid = store.playlists.upsert_playlist(iid, f"blend-{i}", f"Playlist {i}", 1, f"blend-{i}", 0)
        store.playlists.set_playlist_tracks(pid, [tid])
        pids.append(pid)
        key = f"track {i}|artist"
        vectors.append((key, np.array([1, i + 1], dtype=np.float32).tobytes()))
        for j in range(plays):
            store.history.record_history_plays(iid, j * 86400.0, [key], source_timezone="UTC")
    store.rec_model.replace_rec_vectors(vectors)
    store.settings.set_setting("rec_dim", "2")

    panel = taste_viz.playlist_influence_panel(store, top=2)

    assert panel["basis"] == "plays"
    assert panel["contexts_total"] == 4 and panel["playlist_total"] == 3
    assert panel["unplayed_total"] == 1
    assert panel["show"] is True
    assert panel["average_share"] == "33.33%"
    assert [c["pid"] for c in panel["contexts"]] == pids[:1]
    assert [c["listens"] for c in panel["contexts"]] == [6]
    assert panel["contexts"][0]["genres"] == ["techno"]
    assert [c["percent_label"] for c in panel["segments"]] == ["60%", "40%"]
    assert [c["offset"] for c in panel["segments"]] == pytest.approx([0, 60])
    assert sum(c["weight"] for c in panel["segments"]) == pytest.approx(1)
    assert panel["other"]["title"] == "Other 2 sources"
    assert "listens" not in panel["other"]  # Mixed source support is not a sum of playlist plays.


def test_playlist_influence_hides_equal_weights_before_listening(store):
    iid = store.accounts.upsert_account("main", None, True)
    vectors = []
    for i in range(2):
        tid = store.tracks.upsert_track(f"equal-{i}", f"Track {i}", "Artist", None, None)
        pid = store.playlists.upsert_playlist(iid, f"equal-{i}", f"Playlist {i}", 1, f"equal-{i}", 0)
        store.playlists.set_playlist_tracks(pid, [tid])
        vectors.append((f"track {i}|artist", np.array([1, i + 1], dtype=np.float32).tobytes()))
    store.rec_model.replace_rec_vectors(vectors)
    store.settings.set_setting("rec_dim", "2")

    panel = taste_viz.playlist_influence_panel(store)

    assert panel["basis"] == "equal"
    assert panel["show"] is False
    assert panel["contexts"] == []
    assert panel["other"] is None


def test_playlist_influence_identifies_behavior_fallback_as_listening(store):
    account = store.accounts.upsert_account("main", None, True)
    store.tracks.upsert_track("fallback", "Song", "Band", None, None)
    store.history.record_history_plays(account, 1., ["song|band"], source_timezone="UTC")
    store.rec_model.replace_rec_vectors([("song|band", np.array([1, 0], dtype=np.float32).tobytes())])
    store.settings.set_setting("rec_dim", "2")

    panel = taste_viz.playlist_influence_panel(store)

    assert panel["basis"] == "listening" and panel["playlist_total"] == 0
    assert panel["show"] is False
    assert panel["contexts"] == []


def test_engine_panel_reports_counts_without_loading_playlist_model(no_database, monkeypatch):
    store = repository_store(settings={'get_setting': None}, rec_model={'rec_vectors_count': 0})
    def unexpected(*args, **kwargs):
        raise AssertionError("Technical setup must not load playlist taste")

    monkeypatch.setattr(taste_viz.scoring, "playlist_taste", unexpected)
    panel = taste_viz.engine_panel(store)
    assert panel["vectors"] == 0
    store.rec_model.rec_vectors_count.assert_called_once_with()
    assert panel["dim"] >= 1
