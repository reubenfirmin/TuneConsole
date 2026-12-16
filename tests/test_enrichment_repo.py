"""EnrichmentRepo: log rows, conflict upsert/reopen rule, resolution overwrite, scoped queries."""
import json
from tests.metadata_provenance_support import provider_result


def _track(store, title="Hyperballad", artist="Bjork", genre=None, year=None):
    tid = store.tracks.upsert_track("v_" + title, title, artist, None, 200)
    if genre or year:
        store.enrichment.apply_provider_fields(tid, 'musicbrainz', {'genre': genre, 'year': year})
        provider_result(store, tid, 'musicbrainz', {'genre': genre, 'year': year})
    if genre:
        store.tracks.set_track_genre(tid, genre)
    return tid


def test_log_enrichment_rows(store):
    tid = _track(store)
    recording = store.tracks.catalog_subject(tid)['recording_id']
    assert tuple(store.conn.execute('SELECT title,artist FROM catalog_tracks WHERE id=?', (tid,)).fetchone()) == (
        'Hyperballad', 'Bjork')
    ingestion = {tuple(row) for row in store.conn.execute(
        'SELECT source,field FROM item_field_sources WHERE entry_id=?', (tid,)).fetchall()}
    assert {('youtube', 'title'), ('youtube', 'artist')} <= ingestion
    other = _track(store, title='Other')
    provider_result(store, tid, 'musicbrainz', {'genre': 'Electronic'}, run_id='run1')
    provider_result(store, tid, 'discogs', {'genre': 'Art Pop'}, run_id='run1')
    provider_result(store, other, 'lastfm', {'genre': 'Rock'}, run_id='run1')
    provider_result(store, tid, 'lastfm', {'genre': 'Jazz'}, run_id='another-run', now=2)
    states = store.enrichment_state.enrichment_provider_state(recording)
    assert {name: row['fields'] for name, row in states.items()} == {
        'musicbrainz': {'genre': 'Electronic'}, 'discogs': {'genre': 'Art Pop'}, 'lastfm': {'genre': 'Jazz'}}
    assert states['musicbrainz']['run_id'] == states['discogs']['run_id'] == 'run1'
    assert states['lastfm']['run_id'] == 'another-run'
    assert states['musicbrainz']['at'] == 1 and states['lastfm']['at'] == 2
    assert {tuple(row) for row in store.conn.execute(
        'SELECT source,field FROM item_field_sources WHERE entry_id=?', (tid,)).fetchall()} >= {
        ('youtube', 'title'), ('youtube', 'artist')}


def test_genre_provenance_returns_latest_value_per_provider_and_current(store):
    tid = _track(store, genre="Art Pop")
    provider_result(store, tid, 'lastfm', {'genre': 'Electronic'}, now=1, run_id='run1')
    provider_result(store, tid, 'lastfm', {'genre': 'Art Pop'}, now=2, run_id='run2')
    provider_result(store, tid, 'discogs', {'genre': None}, now=2, run_id='run2')

    result = store.enrichment_reports.genre_provenance(tid)

    assert result["current"] == "Art Pop"
    assert sorted(result['candidates'], key=lambda row: row['provider']) == [
        {"provider": "discogs", "value": ""},
        {"provider": "lastfm", "value": "Art Pop"},
        {"provider": "musicbrainz", "value": "Art Pop"},
    ]


def test_genre_provenance_falls_back_to_retained_conflict_candidates(store):
    tid = _track(store, genre="Electronic")
    store.enrichment.upsert_conflict(tid, "genre", [{"provider": "musicbrainz", "value": "Electronic"},
                                          {"provider": "discogs", "value": "Art Pop"}])
    assert store.enrichment_reports.genre_provenance(tid)["candidates"] == [
        {"provider": "musicbrainz", "value": "Electronic"},
        {"provider": "discogs", "value": "Art Pop"},
    ]


def test_upsert_conflict_then_resolve_overwrites_column(store):
    tid = _track(store, genre="Electronic")
    cands = [{"provider": "musicbrainz", "value": "Electronic"},
             {"provider": "discogs", "value": "Art Pop"}]
    store.enrichment.upsert_conflict(tid, "genre", cands)
    assert store.enrichment_reports.conflict_count_for_playlist  # method exists
    store.enrichment.resolve_conflict(tid, "genre", "Art Pop")
    # canonical column overwritten...
    assert store.conn.execute("SELECT genre FROM catalog_tracks WHERE id=?", (tid,)).fetchone()["genre"] == "Art Pop"
    # ...and the conflict marked resolved
    row = store.conn.execute("SELECT id,resolved FROM enrichment_conflict "
                             "WHERE track_id=? AND field=?", (tid, "genre")).fetchone()
    assert row['resolved'] == 1
    head = next(row for row in store.enrichment.repository.conflict_inputs(tid)['conflicts'] if row['field'] == 'genre')
    document = store.enrichment.files.read('conflicts', (head['id'],), head['revision'],
                                          reference=head['evidence']['file'])
    assert document['resolution'][1] == 'Art Pop'


def test_resolved_conflict_stays_resolved_on_same_rerun(store):
    tid = _track(store)
    cands = [{"provider": "musicbrainz", "value": "Electronic"},
             {"provider": "discogs", "value": "Art Pop"}]
    store.enrichment.upsert_conflict(tid, "genre", cands)
    store.enrichment.resolve_conflict(tid, "genre", "Art Pop")
    store.enrichment.upsert_conflict(tid, "genre", cands)            # same candidates again
    assert store.conn.execute("SELECT resolved FROM enrichment_conflict WHERE track_id=? AND field=?",
                              (tid, "genre")).fetchone()["resolved"] == 1


def test_user_resolved_conflict_keeps_choice_and_retains_new_value(store):
    tid = _track(store)
    store.enrichment.upsert_conflict(tid, "genre", [{"provider": "musicbrainz", "value": "Electronic"},
                                         {"provider": "discogs", "value": "Art Pop"}])
    store.enrichment.resolve_conflict(tid, "genre", "Art Pop")
    store.enrichment.upsert_conflict(tid, "genre", [{"provider": "musicbrainz", "value": "Electronic"},
                                         {"provider": "lastfm", "value": "Trip Hop"}])  # new option
    assert store.conn.execute("SELECT resolved FROM enrichment_conflict WHERE track_id=? AND field=?",
                              (tid, "genre")).fetchone()["resolved"] == 1
    assert store.tracks.get_track_enrichment(tid)[0] == 'Art Pop'
    assert {'provider': 'lastfm', 'value': 'Trip Hop'} in store.enrichment_reports.genre_provenance(tid)['candidates']


def test_conflict_count_and_list_scoped_to_playlist(store):
    iid = store.accounts.upsert_account("main", None, True)
    tid = _track(store, title="A")
    other = _track(store, title="B")
    plid = store.playlists.upsert_playlist(iid, "PL", "Mix", 1, "h", 1000.0)
    store.playlists.set_playlist_tracks(plid, [tid])               # attach only `tid`
    store.enrichment.upsert_conflict(tid, "genre", [{"provider": "a", "value": "x"}, {"provider": "b", "value": "y"}])
    store.enrichment.upsert_conflict(other, "genre", [{"provider": "a", "value": "x"}, {"provider": "b", "value": "y"}])
    assert store.enrichment_reports.conflict_count_for_playlist(plid) == 1   # only the attached track
    lst = store.enrichment_reports.unresolved_conflicts_for_playlist(plid)
    assert len(lst) == 1 and lst[0]["field"] == "genre"
    assert [c["value"] for c in lst[0]["candidates"]] == ["x", "y"]


def test_resolve_conflict_rejects_unknown_field(store):
    tid = _track(store)
    import pytest
    with pytest.raises(ValueError):
        store.enrichment.resolve_conflict(tid, "not_a_field", "x")


def test_conflict_current_value_keeps_historical_provider_evidence(store):
    tid = _track(store, genre="Electronic")
    provider_result(store, tid, 'lastfm', {'genre': 'Electronic'}, run_id='old-run')
    store.enrichment.upsert_conflict(tid, "genre", [{"provider": "lastfm", "value": "Rock"},
                                         {"provider": "discogs", "value": "Pop"}])
    conflict = store.enrichment_reports.enrichment_conflict_detail(tid, "genre")
    current, *alternatives = conflict["options"]
    assert current["value"] == "Electronic" and current["current"]
    assert current["providers"] == ["musicbrainz", "lastfm"]
    assert current["source_note"] == "Your choice"
    assert [o["value"] for o in alternatives] == ["Rock", "Pop"]


def test_current_numeric_option_merges_matching_provider_values(store):
    tid = _track(store)
    store.enrichment.apply_provider_fields(tid, 'deezer', {'bpm': 120.0})
    store.enrichment.upsert_conflict(tid, "bpm", [{"provider": "deezer", "value": 120},
                                       {"provider": "acousticbrainz", "value": 124}])
    options = store.enrichment_reports.enrichment_conflict_detail(tid, "bpm")["options"]
    assert len(options) == 2
    assert options[0]["current"] and options[0]["providers"] == ["deezer"]
    assert store.enrichment.resolve_enrichment_candidate(tid, "bpm", options[0]["value"])
    assert store.tracks.get_track_audio(tid)[0] == 120.0


def test_unset_current_value_is_an_explicit_option(store):
    tid = _track(store)
    store.enrichment.upsert_conflict(tid, "year", [{"provider": "musicbrainz", "value": "1995"},
                                        {"provider": "discogs", "value": "1996"}])
    option = store.enrichment_reports.enrichment_conflict_detail(tid, "year")["options"][0]
    assert option["value"] == "" and option["label"] == "Not set" and option["current"]
    assert store.enrichment.resolve_enrichment_candidate(tid, "year", "")
    assert store.tracks.get_track_enrichment(tid)[1] in (None, "")
