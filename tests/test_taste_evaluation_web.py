"""Autotune reports, recommendation previews and baseline comparisons."""
import json
import re

import pytest

from tests.taste_support import _client

def test_autotune_done_status_refreshes_model_status(store):
    c = _client(store)
    # The completed (idle) status poll fires the event the Model status card listens for.
    s = c.get("/taste/autotune-status")
    assert s.headers.get("HX-Trigger") == "autotune-done"
    # The Model status fragment renders and re-arms its own auto-refresh listener.
    m = c.get("/taste/model-status")
    assert m.status_code == 200
    assert 'id="model-status"' in m.text
    assert "Library recordings modeled" in m.text
    # The page wires the card to listen for autotune-done.
    page = c.get("/taste/panels/health").text
    assert "autotune-done from:body" in page


def test_taste_page_empty_autotune_state(store):
    html = _client(store).get("/taste/panels/health").text
    assert "First comparison hasn’t run yet" in html
    assert 'value="0" max="44"' in html  # Fourteen training days before the 30-day holdout.
    assert "Compare model setups</button>" not in html


def test_taste_preview_renders_without_recs(store):
    c = _client(store)
    assert c.get("/taste/preview").status_code == 200     # no model yet -> still 200


def test_taste_preview_explains_what_is_compared(store):
    html = _client(store).get("/taste/panels/experiment").text
    preview = html.split('id="taste-preview"', 1)[1]
    for text in ("Preview &amp; compare", "Home’s familiar-music mix",
                 "same library, listening history, and model", "Sample current suggestions"):
        assert text in preview
    assert '/taste/experiment-profiles/compare' not in preview
    assert 'Save a' in preview and 'starting point' in preview


def test_experiment_comparison_explains_cap_and_score_at_same_rank(store, monkeypatch):
    from types import SimpleNamespace
    from yt_playlist.controllers.taste_experiments import TasteExperiments
    from yt_playlist.library import taste_experiment_preview
    from yt_playlist.rec import rec_params, surface_values

    client = _client(store)
    path = '/taste/experiment-profiles'
    assert client.post('/taste/param', data={'name': 'facet_gain', 'value': '0.55'}).is_success
    assert client.post('/taste/param', data={'name': 'audio_transient_w', 'value': '0.6'}).is_success
    assert client.post(path, data={'name': 'More influence', 'facet_gain': '0.75'}).is_success
    experiments = TasteExperiments(store.settings, store.rec_model)
    identity = next(iter(experiments.profiles()))
    assert experiments.captured_values(identity)['facet_gain'] == 0.55
    assert client.post('/taste/param', data={'name': 'facet_gain', 'value': '0.35'}).is_success
    assert client.post('/taste/param', data={'name': 'audio_transient_w', 'value': '0.9'}).is_success

    def wheelhouse(reader):
        higher = rec_params.get_param(reader, 'facet_gain') == 0.55
        tracks = [('Consume', 2.0743 if higher else 2.0958, 1.3996 / 1.4),
                  ('Some Sunsick Day', (1.1969 if higher else 1.2093) / 0.9, 0.9),
                  ('Endless Sacrifice', (1.1268 if higher else 1.1384) / 0.85, 0.85),
                  ('A Deep Cut', 1.0, 0.6)]
        rows, traces = [], {}
        for title, multiplier, base in tracks:
            rows.append(dict(key=title, title=title, artist='Artist', album='', video_id=None,
                             thumbnail=None, plays=0))
            traces[title] = dict(axis_product=multiplier, axis_applied=min(1.4, multiplier),
                                 axis_cap=1.4, rank_base=base, final=base * min(1.4, multiplier),
                                 axes={'artist': multiplier}, audio_delta=0.)
        sources = [(rows[:-1], lambda _: 'Matches your taste', 'neighbourhood'),
                   (rows[-1:], lambda _: 'From your library', 'deep_cut')]
        scores = {key: trace['final'] for key, trace in traces.items()}
        return SimpleNamespace(wheelhouse=lambda *args, **kwargs: surface_values.wheelhouse_values(
            sources, scores, {'lane:deep_cut': 0.4}, (), (), 24, traces=traces, explain=True))

    monkeypatch.setattr(taste_experiment_preview, 'queries', wheelhouse)
    result = client.post(path + '/compare', data={'profile': [identity, 'current', 'current']})
    assert result.is_success
    html = result.text
    assert html.count('aria-label="Use More influence as current settings"') == 1
    assert 'from 2.0958 to 2.0743. The 1.4000 cap kept the score the same.' in html
    changed = re.findall(r'<td data-outcome="score">(.*?)</td>', html, re.S)
    sunsick, endless = [' '.join(re.sub(r'<[^>]+>', ' ', cell).split()) for cell in changed]
    assert 'Score changed · same rank #2 Score 1.1969' in sunsick
    assert 'Recent genre, era, and artist influence' in sunsick
    assert rec_params.PARAMS_BY_NAME['audio_transient_w'].label not in sunsick
    assert 'lowered its score. It stayed ahead of Endless Sacrifice.' in sunsick
    assert 'lowered its score. It stayed behind Some Sunsick Day.' in endless
    plain = ' '.join(re.sub(r'<[^>]+>', ' ', html).split())
    assert 'It stayed ahead of Endless Sacrifice in Taste matches (1.1969 vs 1.1268).' in plain
    assert 'Taste matches was due before Deep cuts, based on their weights and how many songs each had already supplied.' in plain
    assert 'This song matches your playlists, listening history and preferences.' in plain
    assert 'Its priority was 1 divided by 2 (earlier picks plus one), giving 0.5.' in plain
    assert 'Deep cuts had priority 0.4 for this turn.' in plain
    assert 'Changed results' in plain and 'Changed picks' not in plain
    assert 'Source priority' not in plain
    assert 'It stayed behind Some Sunsick Day in Taste matches (1.1268 vs 1.1969).' in plain
    assert 'Taste matches was the only category with an eligible song for this slot.' in plain
    assert 'Same 4 songs, same order.' in html
    assert '2 changed score; 2 kept the same rank and score.' in html
    assert '1 score was held at the preference limit.' in html
    for score in ('1.3996', '1.2093', '1.1969', '1.1384', '1.1268'):
        assert f'Score {score}' in html
    assert html.count('<summary>Ranking details for') == 4


def test_experiment_comparison_uses_matching_saved_point_once(store, monkeypatch):
    from types import SimpleNamespace
    from yt_playlist.controllers.taste_experiments import TasteExperiments
    from yt_playlist.library import taste_experiment_preview
    from yt_playlist.rec import rec_params

    experiments = TasteExperiments(store.settings, store.rec_model)
    experiments.save('First capture')
    rec_params.set_param(store, 'facet_gain', 0.55)
    experiments.save('Higher preferences')
    identities = {profile['name']: identity for identity, profile in experiments.profiles().items()}
    empty = {'items': [], 'decisions': {}, 'traces': {}, 'blocked': set(),
             'muted': set(), 'candidates': set()}
    monkeypatch.setattr(taste_experiment_preview, 'queries',
                        lambda reader: SimpleNamespace(wheelhouse=lambda *args, **kwargs: empty))

    selected, rows = taste_experiment_preview.compare(
        store, 1, [identities['First capture'], identities['Higher preferences']])
    assert [profile['name'] for profile in selected] == ['Higher preferences', 'First capture']
    assert rows == []
    selected, _ = taste_experiment_preview.compare(store, 1, [identities['Higher preferences']])
    assert [profile['name'] for profile in selected] == ['Higher preferences']


def test_experiment_summary_counts_each_profile_against_the_baseline():
    from yt_playlist.library.taste_experiment_preview import presentation

    profiles = [{'id': name} for name in ('current', 'same', 'different')]
    def result(kind=None, picked=True):
        return {'kind': kind, 'decision': {} if picked else None}

    rows = [
        {'results': [result(), result('same'), result('moved')]},
        {'results': [result(), result('same'), result('left', False)]},
        {'results': [result(picked=False), result('score', False), result('entered')]},
    ]
    # A capped preference component does not mean the total score was held:
    # another component can still change it.
    rows[0]['results'][2].update(capped=True, score_changed=True)
    view = presentation(profiles, rows)
    same, different = view['summaries'][1:]
    assert same['headline'] == 'Same 2 songs, same order.'
    assert same['detail'] == 'Scores unchanged.'
    assert different['headline'] == '1 added, 1 removed'
    assert different['counts'] == {'entered': 1, 'left': 1, 'moved': 1, 'score': 0}
    assert different['capped'] == 0
    assert len(view['changed_rows']) == 3 and not view['held_rows']


@pytest.mark.parametrize(
    ("now_delta", "session_delta"),
    [(-0.01, 0.0), (0.0, -0.02), (-0.01, -0.02)],
    ids=["now-only", "today-only", "now-and-today"],
)
def test_taste_preview_explains_production_score_trace_in_plain_language(
    store, monkeypatch, now_delta, session_delta,
):
    from yt_playlist.rec import surfaces
    trace = {"durable": 0.4, "transient_delta": 0.1,
             "now_delta": now_delta, "session_delta": session_delta,
             "audio_delta": 0.03, "negative_delta": -0.05,
             "combined": 0.48 + now_delta + session_delta, "rank_base": 0.8,
             "axes": {"genre": 1.2, "era": 1.0},
             "axis_labels": {"genre": "electronic", "era": "2010s"},
             "axis_product": 1.2, "axis_applied": 1.2, "axis_cap": 1.4,
             "final": 0.96, "contexts": [{"name": "Night drive", "contribution": 0.3}]}
    item = surfaces.ForYouItem("Track", "Artist", "", "v", None, 0, "reason",
                                key="track|artist", lane="neighbourhood", trace=trace)
    monkeypatch.setattr(surfaces, "taste_sample", lambda *a, **kw: [item])

    html = _client(store).get("/taste/preview").text

    assert "Why this pick" in html
    assert "Night drive" in html and "recent listening favors it" in html
    assert ("Your current session makes it a weaker match." in html) == (now_delta < 0)
    assert ("Today's listening makes it a weaker match." in html) == (session_delta < 0)
    assert "It resembles music you disliked" not in html
    assert "genre preference favors it (electronic)" in html
    assert "<details" not in html


