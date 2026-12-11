"""Only complete, successful provider agreement retires a current metadata conflict."""
import pytest

from tests.test_waterfall import FakeProv, _cfg, _run, _track
from yt_playlist.providers.base import EnrichmentResult
from yt_playlist.util import net


@pytest.fixture
def conflict(store):
    track = _track(store)
    iid = store.accounts.upsert_account("Main", None, True)
    playlist = store.playlists.upsert_playlist(iid, "PL", "Library", 1, "", 100)
    store.playlists.set_playlist_tracks(playlist, [track["id"]])
    providers = [FakeProv("musicbrainz", {"Hyperballad": {"genre": "Rock", "year": "2000"}}),
                 FakeProv("discogs", {"Hyperballad": {"genre": "Pop", "year": "2001"}})]
    config = _cfg(("musicbrainz", True), ("discogs", True))
    _run(store, [track], providers, config)
    assert store.enrichment_reports.conflict_count_for_playlist(playlist) == 2
    return track, playlist, providers, config


def _statuses(store, track):
    rows = store.enrichment.repository.conflict_inputs(track["id"])["conflicts"]
    return {"year" if row["field"] == "mb_year" else row["field"]: row["status"] for row in rows}


def _candidates(store, track):
    return {field: store.enrichment_reports.enrichment_conflict_detail(track["id"], field)["candidates"]
            for field in ("genre", "year")}


def test_agreement_retires_conflicts_but_keeps_historical_evidence(store, conflict):
    track, playlist, providers, config = conflict
    previous = _candidates(store, track)
    providers[1]._by_title = providers[0]._by_title
    _run(store, [track], providers, config)
    assert store.enrichment_reports.conflict_count_for_playlist(playlist) == 0
    assert store.enrichment_reports.unresolved_conflicts_for_playlist(playlist) == []
    assert _statuses(store, track) == {"genre": 2, "year": 2}
    reports = store.enrichment_reports.repository
    for field, candidates in previous.items():
        retained = reports.provider_findings(track['id'], field)
        assert all({key: candidate[key] for key in ('provider', 'value')}
                   in [{key: row[key] for key in ('provider', 'value')} for row in retained]
                   for candidate in candidates)
    current = _candidates(store, track)
    assert {field: {(row['provider'], row['value']) for row in candidates}
            for field, candidates in current.items()} == {
        'genre': {('musicbrainz', 'Rock'), ('discogs', 'Rock')},
        'year': {('musicbrainz', '2000'), ('discogs', '2000')},
    }
    assert store.tracks.get_track_enrichment(track["id"]) == ("Rock", "2000")
    # Even the original options become a current disagreement again after automatic retirement.
    providers[1]._by_title = {"Hyperballad": {"genre": "Pop", "year": "2001"}}
    _run(store, [track], providers, config)
    assert store.enrichment_reports.conflict_count_for_playlist(playlist) == 2


@pytest.mark.parametrize("problem", ["timeout", "breaker", "disabled", "unavailable", "no-match", "missing-field"])
def test_partial_evidence_cannot_retire_previous_disagreements(store, conflict, problem):
    track, playlist, providers, config = conflict
    providers[1]._by_title = {"Hyperballad": {"genre": "Rock", "year": "2000"}}
    if problem == "timeout":
        def probe(track, store):
            net.record_probe_failure("request timed out")
            return EnrichmentResult("discogs", {"genre": "Rock", "year": "2000"})
        providers[1].probe = probe
    elif problem == "breaker":
        providers[1].tripped = lambda: True
    elif problem == "disabled":
        config[1]["enabled"] = False
    elif problem == "unavailable":
        providers[1]._avail = False
    elif problem == "no-match":
        providers[1]._by_title = {}
    else:
        providers[1]._by_title = {"Hyperballad": {"genre": "Rock"}}
    _run(store, [track], providers, config)
    statuses = _statuses(store, track)
    assert statuses["year"] == 0
    assert statuses["genre"] == (2 if problem == "missing-field" else 0)


def test_all_previous_candidate_providers_must_return_the_field(store, conflict):
    track, playlist, providers, config = conflict
    providers[1]._by_title = providers[0]._by_title
    store.enrichment.upsert_conflict(track["id"], "genre", [
        {"provider": "musicbrainz", "value": "Rock"}, {"provider": "discogs", "value": "Pop"},
        {"provider": "lastfm", "value": "Jazz"}])
    _run(store, [track], providers, config)
    assert _statuses(store, track)["genre"] == 0


def test_partial_disagreement_cannot_drop_an_unrefreshed_candidate_before_later_agreement(store, conflict):
    track, playlist, providers, config = conflict
    store.enrichment.upsert_conflict(track["id"], "genre", [
        {"provider": "musicbrainz", "value": "Rock"}, {"provider": "discogs", "value": "Pop"},
        {"provider": "lastfm", "value": "Jazz"}])
    _run(store, [track], providers, config)  # Last.fm skipped while the others still disagree.
    providers[1]._by_title = providers[0]._by_title
    _run(store, [track], providers, config)
    assert _statuses(store, track)["genre"] == 0


def test_agreement_preserves_user_resolution_when_providers_later_disagree(store, conflict):
    track, playlist, providers, config = conflict
    store.enrichment.resolve_conflict(track["id"], "genre", "Chosen")
    providers[1]._by_title = providers[0]._by_title
    _run(store, [track], providers, config)
    assert _statuses(store, track)["genre"] == 1
    assert store.tracks.get_track_enrichment(track["id"])[0] == "Chosen"
    providers[1]._by_title = {"Hyperballad": {"genre": "Pop", "year": "2000"}}
    _run(store, [track], providers, config)
    assert _statuses(store, track)["genre"] == 1
    providers[1]._by_title = {"Hyperballad": {"genre": "Jazz", "year": "2000"}}
    _run(store, [track], providers, config)
    assert _statuses(store, track)["genre"] == 1
    assert store.enrichment_reports.conflict_count_for_playlist(playlist) == 0
    assert store.tracks.get_track_enrichment(track["id"])[0] == "Chosen"


def test_agreement_from_an_associated_item_retires_recording_facts_only(store, conflict):
    track, playlist, providers, config = conflict
    other = store.tracks.upsert_track("alternate", "Hyperballad", "Bjork", None, 200)
    store.tracks.associate_youtube_item("alternate", store.tracks.catalog_subject(track["id"])["recording_id"],
        source="user", evidence={"verified": True}, now=200)
    providers[1]._by_title = providers[0]._by_title
    _run(store, [store.tracks.catalog_subject(other)], providers, config)
    assert _statuses(store, track) == {"genre": 2, "year": 0}
