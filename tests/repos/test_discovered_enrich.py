"""Discovery persistence and participation in the shared enrichment queue."""
from tests.enrichment_support import complete_discovered


def test_batch_is_newest_first_and_excludes_enriched(store):
    s = store
    s.discovery.upsert_discovered_track("a|x", "v1", "A", "X", None, None, None, None, "radio:s", 100.0)
    s.discovery.upsert_discovered_track("b|y", "v2", "B", "Y", None, None, None, None, "radio:s", 200.0)
    batch = s.enrichment_queue.next_enrich_batch(10)
    assert [r["identity_key"] for r in batch] == ["b|y", "a|x"]   # found_at DESC
    assert batch[0]["video_id"] == "v2" and batch[0]["artist"] == "Y" and batch[0]["title"] == "B"
    s.enrichment_queue.mark_recordings_enriched([batch[0]['recording_id']], 300.0)
    assert [r["identity_key"] for r in s.enrichment_queue.next_enrich_batch(10)] == ["a|x"]


def test_provider_metadata_reaches_discovery_audio_projection(store):
    s = store
    s.discovery.upsert_discovered_track("a|x", "v1", "A", "X", None, None, None, None, "radio:s", 100.0)
    entry = s.discovery.discovered_tracks_by_keys(['a|x'])['a|x']['id']
    s.enrichment.apply_provider_fields(entry, 'deezer', {
        'genre': 'techno', 'year': '2019', 'bpm': 128.0, 'danceability': .9,
        'popularity': 999, 'label': 'Because Music'})
    recording = s.tracks.catalog_subject(entry)['recording_id']
    s.enrichment.refresh_genre(recording, {'deezer': 'techno'}, ('deezer',),
                               source_tag='techno', now=100.0)
    row = s.discovery.discovered_tracks_by_keys(["a|x"])["a|x"]
    assert row["genre"] == "Techno" and row["year"] == "2019"
    assert row["audio"]["bpm"] == 128.0 and row["audio"]["danceability"] == 0.9
    assert "popularity" not in row["audio"] and "label" not in row["audio"]


def test_provider_refresh_preserves_genre_when_new_value_is_missing(store):
    s = store
    s.discovery.upsert_discovered_track("a|x", "v1", "A", "X", None, None, "house", "2001", "radio:s", 100.0)
    entry = s.discovery.discovered_tracks_by_keys(['a|x'])['a|x']['id']
    s.tracks.set_track_genre(entry, 'House')
    s.enrichment.apply_provider_fields(entry, 'musicbrainz', {'genre': None, 'year': '2002'})
    row = s.discovery.discovered_tracks_by_keys(["a|x"])["a|x"]
    assert row["genre"] == "House" and row["year"] == "2002"


def test_rediscovery_preserves_enrichment_when_catalog_metadata_is_missing(store):
    s = store
    s.discovery.upsert_discovered_track("a|x", "v1", "A", "X", None, None, None, None, "radio:s", 100.0)
    entry = s.discovery.discovered_tracks_by_keys(['a|x'])['a|x']['id']
    s.enrichment.apply_provider_fields(entry, 'deezer', {'genre': 'techno', 'year': '2020', 'bpm': 128.0, 'danceability': .8})
    recording = s.tracks.catalog_subject(entry)['recording_id']
    s.enrichment.refresh_genre(recording, {'deezer': 'techno'}, ('deezer',),
                               source_tag='techno', now=100.0)
    complete_discovered(s, ['a|x'], 200.0)
    s.discovery.upsert_discovered_track("a|x", "v1", "A", "X", "Album", None, None, None, "album", 300.0)
    row = s.discovery.discovered_tracks_by_keys(["a|x"])["a|x"]
    assert row["genre"] == "Techno" and row["year"] == "2020"
    assert row["audio"] == {"bpm": 128.0, "danceability": .8}
    assert s.enrichment_reports.coverage_stats(include_discovery=True)["processed"] == 1
