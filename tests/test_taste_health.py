"""Route smoke test for the §1 model-health panel (/taste/recall): it must render without a template
error both when the model is empty (no vectors/history) and when a graduation has been logged."""

from yt_playlist.rec import graduation, rec_params, scorecard
from yt_playlist.util.matching import identity_key
from tests.conftest import FakeClient
from tests.web_support import account_client


def _client(store):
    store.accounts.upsert_account("main", None, True)
    from yt_playlist.rec import model_health
    assert model_health.prepare(store, 1000) is not None
    return account_client(store, now=1000.0)[0]


def test_health_panel_renders_when_empty(store):
    r = _client(store).get("/taste/recall")
    assert r.status_code == 200
    assert "Not enough playlist data" in r.text
    assert "Not enough history" in r.text
    assert "Not enough track details" in r.text
    assert "No recommendations tracked yet" in r.text
    assert "at least five modeled tracks" in r.text


def test_health_panel_separates_spotify_history_and_explains_effects(store):
    client = _client(store)
    iid = store.accounts.get_accounts()[0].id
    store.history.import_listening_events(iid,[('spotify-only',None,1700000000)],source='spotify_export')
    store.history.import_listening_events(iid,[('takeout-only',None,1700000100)],source='takeout')
    response = client.get('/taste/panels/health')
    assert response.status_code == 200
    assert 'Spotify listening history' in response.text
    assert '1 timestamped plays across 1 library tracks' in response.text
    assert 'gradually update saved taste preferences' in response.text
    assert 'Import Spotify history' in response.text


def test_health_panel_shows_graduation_counts(store):
    tid = store.tracks.upsert_track("v1", "song", "band", None, None)
    store.tracks.set_track_genre(tid, "Techno")
    graduation.graduate_moods(store, [identity_key("song", "band")], 2.0, 1000.0,
                             source=rec_params.get_param(store, "source_w_vibe"), source_label="vibe")
    r = _client(store).get("/taste/recall")
    assert r.status_code == 200
    assert "Saved preference updates" in r.text and "More/less requests" in r.text


def test_health_panel_explains_unknown_historical_play_provenance(store):
    client = _client(store)
    store.rec_ledger.record_served_impressions("one", "home", [{
        "lane": "wheelhouse", "identity_key": "song|band", "rank": 1,
    }], 100)
    store.history.import_play_events(store.accounts.get_accounts()[0].id, [("song|band", "v1", 120)])
    response = client.get("/taste/recall")
    assert response.status_code == 200
    assert "Playlist context wasn’t recorded for plays of 1 recommendation." in response.text
    assert "0 played directly; 0 played through generated playlists." in response.text


def test_health_checks_show_zero_scores_and_explain_samples(store, monkeypatch):
    from yt_playlist.rec import eval_recs

    monkeypatch.setattr(eval_recs, "recall_at_k", lambda *args, **kwargs:
                        {"recall_at_k": 0.0, "k": 20, "trials": 6, "lift": None})
    monkeypatch.setattr(eval_recs, "rolling_temporal_recall", lambda *args, **kwargs:
                        {"recall": 0.0, "k": 20, "trials": 12, "viable_windows": 2,
                         "requested_windows": 3, "generated_excluded": 4})
    monkeypatch.setattr(eval_recs, "projection_recall", lambda *args, **kwargs:
                        {"recall": 0.0, "k": 20, "trials": 24,
                         "breakdown": {"by_coverage": {"genre+year": {"recall": 0.0, "trials": 24}}}})
    monkeypatch.setattr(scorecard, "recommendation_scorecard", lambda *args, **kwargs:
                        {"impressions": 10, "played": 0, "acceptance_rate": 0.0,
                         "organic": 0, "generated": 0, "powered": False, "min_impressions": 50,
                         "open": 0, "start": 0, "save": 0, "promotion": 0, "conversion": 0,
                         "cold_impressions": 0, "unique_artists": 0, "unique_genres": 0,
                         "by_ownership": {}, "by_metadata": {}})
    html = _client(store).get("/taste/recall").text
    assert html.count('class="model-health-reading">0%') == 4
    assert "Not enough" not in html
    assert "12 test tracks across 2 of 3 test periods" in html
    assert "4 tracks played only through generated recommendations were excluded" in html
    assert "Genre, year" in html and "(24 tracks)" in html
    assert "6 playlists tested" in html
    assert "None" not in html
    assert "Early result" in html and "at least 50" in html


def test_health_summary_does_not_treat_missing_variety_as_focused_taste(store):
    html = _client(store).get("/taste/panels/health").text
    assert "No track similarity model has been built yet" in html
    assert "0 of 0 Library recordings have a genre tag" in html
    assert "focused" not in html.lower()
    assert "/100" not in html


def test_basket_summary_matches_full_rec_baskets(store):
    from tests.enrichment_support import seed_enrichment
    iid = store.accounts.upsert_account("main", None, True)
    t1 = store.tracks.upsert_track("v1", "Song 1", "Artist A", "Album 1", 180)
    t2 = store.tracks.upsert_track("v2", "Song 2", "Artist A", "Album 1", 200)
    t3 = store.tracks.upsert_track("v3", "Song 3", "Artist B", "Album 2", 190)
    t4 = store.tracks.upsert_track("v4", "Long", "Artist C", "Album 3", 99999)
    seed_enrichment(store, t1, "Indie Rock", "2021")
    seed_enrichment(store, t2, "Indie Rock", "2022")
    pl = store.playlists.upsert_playlist(iid, "P1", "Mix", 2, "h", 1.0)
    store.playlists.set_playlist_tracks(pl, [t1, t2])
    keys = {
        store.tracks.identity_key_for_video(v)
        for v in ("v1", "v2", "v3", "v4")
    }
    eligible = store.rec_evidence.eligible_keys()
    baskets = store.rec_evidence.rec_baskets()
    grouped = {k for b in baskets for k in b}
    expected = (len(baskets), {
        'excluded': len(keys - eligible),
        'no_group': len((keys & eligible) - grouped),
        'awaiting_model': len(keys & grouped),
    })
    assert store.rec_evidence.basket_summary(keys) == expected
