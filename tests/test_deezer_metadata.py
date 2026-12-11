"""Deezer's album genre stays release-scoped while track facts reach the catalog."""
import pytest

from yt_playlist.providers import deezer, waterfall
from yt_playlist.providers.base import EnrichmentResult
from tests.metadata_provenance_support import provider_result


def test_provider_year_findings_keep_current_and_historical_source_identity(store):
    first = store.tracks.upsert_track('first', 'Song', 'Artist', None, 200)
    second = store.tracks.upsert_track('second', 'Song', 'Artist', None, 200)
    recording = store.tracks.catalog_subject(first)['recording_id']
    store.tracks.associate_youtube_item('second', recording, source='user', evidence={'verified': True}, now=1)
    provider_result(store, second, 'deezer', {'year': '2000', 'bpm': 120}, now=10, run_id='first-check')
    provider_result(store, first, 'deezer', {'year': '2001', 'bpm': 121}, now=20, run_id='second-check')
    reports = store.enrichment_reports.repository
    assert reports.provider_findings(first, 'year') == [{'provider': 'deezer', 'value': '2001'}]
    assert reports.provider_findings(second, 'year') == [{'provider': 'deezer', 'value': '2000'}]
    for entry in (first, second):
        assert {row['value'] for row in reports.provider_findings(entry, 'bpm')} == {'120', '121'}


@pytest.fixture
def requests(monkeypatch):
    calls = []

    def get_json(url):
        calls.append(url)
        if "/search/track" in url:
            return {"data": [{"id": 42, "title": "Song", "artist": {"name": "Artist"}}]}
        if "/track/42" in url:
            return {"id": 42, "title": "Song", "artist": {"name": "Artist"}, "bpm": 128,
                    "release_date": "2000-01-02", "album": {"id": 99}, "duration": 200}
        if "/album/99" in url:
            return {"id": 99, "genres": {"data": [{"name": "Electronic"}]}, "release_date": "2001-02-03"}
        raise AssertionError(url)

    monkeypatch.setattr(deezer._iao, "get", get_json)
    return calls


def test_probe_exposes_existing_facts_without_extra_requests(requests):
    result = deezer.probe({"title": "Song", "artist": "Artist"})
    assert result.fields == {"bpm": 128, "year": "2000"}
    assert [(row.scope, row.entity_id, row.value) for row in result.observations] == [
        ('release', '99', [{'name': 'Electronic'}])]
    assert len(requests) == 3


@pytest.mark.parametrize("membership", ["library", "discovery"])
@pytest.mark.parametrize("chosen", [False, True])
def test_deezer_only_facts_reach_shared_sink_and_preserve_choices(store, requests, membership, chosen):
    if membership == "library":
        entry = store.tracks.upsert_track("video", "Song", "Artist", "Album", 200)
    else:
        store.discovery.upsert_discovered_track("song|artist", "video", "Song", "Artist", "Album", None,
                                      None, None, "BROWSE", 100)
        entry = store.tracks.track_ids_for_videos(["video"])["video"]
    if chosen:
        store.tracks.set_track_genre(entry, "Chosen genre")
        store.tracks.set_track_year(entry, "1990")

    class EmptyProvider:
        name = "musicbrainz"
        def available(self, store): return True
        def tripped(self): return False
        def probe(self, track, store): return EnrichmentResult(self.name, {})

    events = []
    completed = waterfall.run_waterfall(store, [store.tracks.catalog_subject(entry)],
        [{"name": "musicbrainz", "enabled": True}, {"name": "deezer", "enabled": True}],
        events.append, registry={"musicbrainz": EmptyProvider(), "deezer": deezer})
    assert completed
    assert len(requests) == 3
    assert store.tracks.get_track_enrichment(entry) == (("Chosen genre", "1990") if chosen else ("", "2000"))
    fields = store.enrichment_state.enrichment_attempts("song|artist")["deezer"]["fields"]
    assert 'genre' not in fields and fields["year"] == "2000"
    reports = store.enrichment_reports.repository
    assert not [row for row in reports.provider_findings(entry, 'genre', include_scope=True)
                if row['provider'] == 'deezer']
    for field, value, scope in [("year", "2000", "release"), ("bpm", "128.0", "recording")]:
        logged = reports.provider_findings(entry, field, include_scope=True)
        assert [row for row in logged if row["provider"] == "deezer"] == [
            {"provider": "deezer", "value": value, "field_scope": scope}]
    assert store.tracks.get_track_audio(entry)[0] == 128
