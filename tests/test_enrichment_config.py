"""Enrichment provider config: load merges/repairs, save validates."""
import pytest

from yt_playlist.providers import enrichment as E
from tests.web_support import account_client


def names(cfg):
    return [p["name"] for p in cfg]


def test_load_seeds_default_order_all_enabled(store):
    cfg = E.load_config(store)
    assert names(cfg) == [p["name"] for p in E.PROVIDERS]
    assert all(p["enabled"] for p in cfg)


def test_load_drops_unknown_and_appends_missing(store):
    # Saved state knows only deezer (+ a bogus name); the rest must be appended, enabled.
    store.settings.set_values({'enrichment:bogus:position': '0', 'enrichment:bogus:enabled': '1',
                               'enrichment:deezer:position': '0', 'enrichment:deezer:enabled': '0'})
    cfg = E.load_config(store)
    assert "bogus" not in names(cfg)
    assert names(cfg)[0] == "deezer"                       # saved order preserved
    assert set(names(cfg)) == {p["name"] for p in E.PROVIDERS}
    assert next(p for p in cfg if p["name"] == "deezer")["enabled"] is False
    assert next(p for p in cfg if p["name"] == "musicbrainz")["enabled"] is True


def test_load_repairs_acousticbrainz_after_musicbrainz(store):
    store.settings.set_values({'enrichment:acousticbrainz:position': '0',
                               'enrichment:musicbrainz:position': '1'})
    cfg = names(E.load_config(store))
    assert cfg.index("acousticbrainz") > cfg.index("musicbrainz")


def test_load_tolerates_invalid_positions(store):
    store.settings.set_values({'enrichment:deezer:position': 'invalid',
                               'enrichment:lastfm:position': '-1'})
    assert names(E.load_config(store)) == [p["name"] for p in E.PROVIDERS]


def test_save_rejects_acousticbrainz_before_musicbrainz(store):
    with pytest.raises(ValueError):
        E.save_config(store, [{"name": "acousticbrainz", "enabled": True},
                              {"name": "musicbrainz", "enabled": True}])


def test_save_rejects_unknown_name(store):
    with pytest.raises(ValueError):
        E.save_config(store, [{"name": "nope", "enabled": True}])


def test_save_roundtrips_reorder_and_disabled(store):
    E.save_config(store, [
        {"name": "lastfm", "enabled": False},
        {"name": "deezer", "enabled": True},
        {"name": "musicbrainz", "enabled": True},
        {"name": "acousticbrainz", "enabled": False},
        {"name": "discogs", "enabled": True},
    ])
    cfg = E.load_config(store)
    assert names(cfg)[:3] == ["lastfm", "deezer", "musicbrainz"]
    assert next(p for p in cfg if p["name"] == "lastfm")["enabled"] is False
    assert next(p for p in cfg if p["name"] == "acousticbrainz")["enabled"] is False


# ── web: the Enrichment tab renders and persists ──────────────────────────────────────
from fastapi.testclient import TestClient                 # noqa: E402
from yt_playlist.web.app import create_app                # noqa: E402
from tests.conftest import FakeClient                     # noqa: E402


def _client(store):
    return account_client(store, now=1000.0)[0]


def test_setup_renders_enrichment_tab(store):
    html = _client(store).get("/setup").text
    assert ">Enrichment<" in html                         # the tab button
    for p in E.PROVIDERS:                                 # every provider card
        assert p["label"] in html
    assert "last.fm/api" in html                          # inline key UI


def test_setup_enrichment_persists_reorder_and_disable(store):
    c = _client(store)
    r = c.post("/setup/enrichment", data={
        "order": ["deezer", "musicbrainz", "acousticbrainz", "lastfm", "discogs"],
        "enabled": ["deezer", "musicbrainz", "acousticbrainz", "discogs"]})  # lastfm unchecked
    assert r.status_code == 200
    cfg = E.load_config(store)
    assert names(cfg)[0] == "deezer"
    assert next(p for p in cfg if p["name"] == "lastfm")["enabled"] is False


def test_setup_enrichment_invalid_order_no_500(store):
    # AcousticBrainz before MusicBrainz: save_config rejects; route swallows it, returns last-good.
    c = _client(store)
    r = c.post("/setup/enrichment", data={
        "order": ["acousticbrainz", "musicbrainz"],
        "enabled": ["acousticbrainz", "musicbrainz"]})
    assert r.status_code == 200
    cfg = names(E.load_config(store))
    assert cfg.index("acousticbrainz") > cfg.index("musicbrainz")
