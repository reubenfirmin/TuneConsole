import io
import json
import zipfile

import pytest

from yt_playlist.library.spotify_data import (SpotifyDataFormatError, import_spotify_data,
                                               prepare_streaming_history)


def _row(title="Song", artist="Artist", ts="2024-01-01T10:00:00Z", uri="spotify:track:abc"):
    return {"ts": ts, "master_metadata_track_name": title,
            "master_metadata_album_artist_name": artist, "spotify_track_uri": uri,
            "ms_played": 180000}


def _zip(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, rows in files.items():
            archive.writestr(name, json.dumps(rows))
    return out.getvalue()


def test_zip_loads_every_audio_history_file_and_ignores_video_and_podcasts():
    raw = _zip({
        "Spotify Extended Streaming History/Streaming_History_Audio_2023.json": [_row(ts="2023-01-01T00:00:00Z")],
        "Spotify Extended Streaming History/Streaming_History_Audio_2024.json": [
            _row(ts="2024-01-01T00:00:00Z"),
            {"ts": "2024-02-01T00:00:00Z", "episode_name": "A podcast",
             "spotify_episode_uri": "spotify:episode:x"}],
        "Spotify Extended Streaming History/Streaming_History_Video_2024.json": [_row(title="Video")],
    })
    rows, quality = prepare_streaming_history(raw)
    assert [row["ts"] for row in rows] == sorted(row["ts"] for row in rows)
    assert len(rows) == 2
    assert quality == {'invalid': 1, 'duplicates': 0, 'conflicting_duplicates': 0,
                       'private': 0, 'short': 0, 'unknown_duration': 0,
                       'parsed': 3, 'eligible': 2, 'skipped': 1}


def test_plain_audio_json_is_supported_and_bad_file_is_rejected():
    rows, quality = prepare_streaming_history(json.dumps([_row()]))
    assert len(rows) == quality['eligible'] == 1 and quality['skipped'] == 0
    with pytest.raises(SpotifyDataFormatError):
        prepare_streaming_history(b"not json")
    with pytest.raises(SpotifyDataFormatError):
        prepare_streaming_history(_zip({"unrelated.json": []}))


def test_import_matches_library_is_idempotent_and_marks_event_source(store):
    store.accounts.upsert_account("main", None, True)
    store.tracks.upsert_track("yt-song", "Song", "Artist", None, 180)
    raw = json.dumps([_row(), _row("Unknown", "Elsewhere", "2024-01-02T10:00:00Z")])
    report = import_spotify_data(store, raw)
    assert report["matched"] == 2 and report["unmatched"] == 0 and report["pending_youtube"] == 1
    assert report["plays_added"] == 2 and report["events_added"] == 2
    recording = store.tracks.track_detail('yt-song')['recording_id']
    ledger, _ = store.tracks.repository.track_play_ledger(recording)
    event, = (row for row in ledger if row['kind'] == 'play')
    assert (event['video_id'], event['source']) == (None, 'spotify_export')
    unresolved = store.tracks.repository.entry_for_source(None, 'spotify:track:abc')
    assert unresolved is not None and unresolved['source_type'] == 'unresolved'
    again = import_spotify_data(store, raw)
    assert again["plays_added"] == 0 and again["events_added"] == 0


def test_no_identity_returns_error(store):
    assert import_spotify_data(store, json.dumps([])) == {"error": "no identity configured"}


@pytest.mark.parametrize('main_brand,other_brand,main_first', [
    (None, None, True), (None, None, False), ('brand', None, False),
    ('brand', 'other-brand', True), ('brand', None, True),
])
def test_local_export_uses_configured_main_identity_instead_of_live_player_account(
        store, main_brand, other_brand, main_first):
    rows = [('main', main_brand, True), ('other', other_brand, False)]
    if not main_first:
        rows.reverse()
    ids = {label:store.accounts.upsert_account(label, brand, main)
           for label,brand,main in rows}
    store.tracks.upsert_track('yt', 'Song', 'Artist', None, 180)
    report = import_spotify_data(store, json.dumps([_row()]))
    assert report['identity_id'] == ids['main']
    event, = store.history.play_events_since(0)
    assert event['account_id'] == ids['main']
    assert store.history.repository.spotify_receipt_counts() == {ids['main']: 1}


def test_local_export_works_when_the_only_identity_is_a_brand_account(store):
    iid = store.accounts.upsert_account('My music', 'brand', True)
    store.tracks.upsert_track('yt', 'Song', 'Artist', None, 180)
    assert import_spotify_data(store, json.dumps([_row()]))['identity_id'] == iid


@pytest.mark.parametrize('field,value', [
    ('master_metadata_track_name', 42), ('master_metadata_album_artist_name', ['Artist']),
    ('spotify_track_uri', {}), ('spotify_track_uri', 'spotify:episode:abc'),
    ('spotify_track_uri', 'spotify:track:'), ('ts', 123), ('ts', '2024-01-01T10:00:00'),
    ('ts', 'invalid'), ('ts','0001-01-01T00:00:00+14:00'),
    ('skipped', 'true'), ('incognito_mode', 1),
])
def test_malformed_fields_are_ignored_without_aborting_file(field, value):
    rows, report = prepare_streaming_history(json.dumps([{**_row(),field:value},_row()]))
    assert len(rows) == 1 and report['invalid'] == 1


def test_quality_rules_and_whitelist_do_not_turn_skips_into_negative_feedback():
    raw = [dict(_row(uri=f'spotify:track:{i}'), **fields) for i,fields in enumerate([
        {'ms_played': 0}, {'ms_played': 29999}, {'ms_played': 30000,'skipped':True},
        {'incognito_mode':True}, {'ms_played':None}, {'ms_played':True},
        {'ms_played':180000,'ip_addr':'PRIVATE','conn_country':'PRIVATE','platform':'PRIVATE',
         'offline_timestamp':123,'reason_end':'trackdone'},
    ])]
    rows, report = prepare_streaming_history(json.dumps(raw))
    assert len(rows) == 2
    assert rows[0]['skipped'] is True
    assert report['short'] == 2 and report['private'] == 1 and report['unknown_duration'] == 2
    assert 'PRIVATE' not in json.dumps(rows)
    assert set(rows[0]) == {'title','artist','ts','spotify_uri','ms_played','skipped',
                            'private','reason_start','reason_end'}


def test_conflicting_duplicates_are_order_independent_and_private_wins():
    copies = [_row(), {**_row(), 'ms_played':0,'skipped':True}, _row()]
    a, report = prepare_streaming_history(json.dumps(copies))
    b, reverse_report = prepare_streaming_history(json.dumps(copies[::-1]))
    assert a == b and report == reverse_report
    assert len(a) == 1 and a[0]['ms_played'] == 180000
    assert report['duplicates'] == 2 and report['conflicting_duplicates'] == 1
    copies.append({**_row(),'incognito_mode':True,'ms_played':0})
    assert prepare_streaming_history(json.dumps(copies))[0] == []


def test_overlap_and_metadata_changes_use_persistent_spotify_occurrence_id(store):
    iid = store.accounts.upsert_account('main',None,True)
    store.tracks.upsert_track('one','Song','Artist',None,180)
    store.tracks.upsert_track('two','Other title','Other artist',None,180)
    first = import_spotify_data(store,json.dumps([_row()]))
    again = import_spotify_data(store,json.dumps([_row('Other title','Other artist')]))
    assert first['events_added'] == 1 and again['events_added'] == 0
    assert len(store.history.play_events_since(0)) == 1
    assert store.history.repository.spotify_receipt_counts() == {iid: 1}


def test_known_catalog_recording_gains_library_membership_from_original_listen(store):
    store.accounts.upsert_account('main', None, True)
    store.tracks.observe_track('catalog', 'Song', 'Artist', duration_s=180)
    key = store.tracks.identity_key_for_video('catalog')
    assert key not in store.rec_query.library_keys()
    result = import_spotify_data(store, json.dumps([_row()]))
    assert result['matched'] == result['events_added'] == 1
    assert key in store.rec_query.library_keys()
    event, = store.history.play_events_since(0)
    assert event['played_at'] == 1704103200
    recording = store.tracks.track_detail('catalog')['recording_id']
    ledger, _ = store.tracks.repository.track_play_ledger(recording)
    assert any(row['kind'] == 'play' and row['source'] == 'spotify_export' for row in ledger)


def test_retained_names_repair_later_catalog_evidence_without_export_or_duplicate_listens(store):
    account = store.accounts.upsert_account('main', None, True)
    raw = json.dumps([dict(_row(), master_metadata_album_album_name='Album',
                           platform='PRIVATE', ip_addr='PRIVATE', reason_end='PRIVATE'),
                      _row('Another', 'Other', uri='spotify:track:two', ts='2024-01-02T10:00:00Z')])
    initial = import_spotify_data(store, raw)
    assert initial['matched'] == 2 and initial['unmatched'] == 0 and initial['pending_youtube'] == 2
    assert store.history.reconcile_spotify(store.tracks.recording_matcher) == 0
    document, = store.history.repository.spotify_source_documents()
    sources = store.history._spotify_sources(document)
    assert sources['spotify:track:abc'] == dict(title='Song', artist='Artist', album='Album')
    assert 'PRIVATE' not in json.dumps(sources)
    # Replacing and deleting the separate library report cannot delete these names.
    store.settings.save_spotify_import_job(dict(status='done', account_id=account, report={}))
    store.settings.delete_setting('spotify_library_import_job')
    store.tracks.observe_track('later', 'Song', 'Artist', album='Album', duration_s=180)
    assert store.history.reconcile_spotify(store.tracks.recording_matcher) == 1
    assert [e for e in store.history.play_events_since(0) if e['identity_key'] == store.tracks.identity_key_for_video('later')][0]['played_at'] == 1704103200
    assert store.history.reconcile_spotify(store.tracks.recording_matcher) == 0
    again = import_spotify_data(store, raw)
    assert again['events_added'] == again['listens_added'] == 0
    assert store.history.repository.spotify_receipt_counts() == {account: 2}
    assert len(store.history.play_events_since(0)) == 2
