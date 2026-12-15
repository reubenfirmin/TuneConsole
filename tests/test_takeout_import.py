"""#61 end-to-end import: parse -> match (videoId exact, title/artist fallback) -> both stores."""
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.library.takeout import import_takeout, seed_discovery_from_unmatched

DAY = 86400.0


def _store(s):
    s.accounts.upsert_account("main", None, True)
    s.tracks.upsert_track("vidA", "Suave", "Danny Wabbit", "", 200)
    s.tracks.upsert_track("vidB", "Pulse", "Klockworks", "", 300)
    return s


def _raw(entries):
    return json.dumps(entries)


def _seed(store, counts, now=1700000000.0, **kwargs):
    import_id = import_takeout(store, '[]')['import_id']
    return seed_discovery_from_unmatched(store, counts, now, import_id=import_id, **kwargs)


def _e(title, artist, vid, iso):
    return {"header": "YouTube Music", "title": f"Watched {title}",
            "titleUrl": f"https://music.youtube.com/watch?v={vid}" if vid else None,
            "subtitles": [{"name": f"{artist} - Topic"}], "time": iso}


def test_video_id_match_and_missing_video_title_fallback_and_unmatched(store):
    s = _store(store)
    entries = [_e("Suave", "Danny Wabbit", "vidA", "2024-01-01T10:00:00Z"),      # videoId match
               _e("Pulse", "Klockworks", None, "2024-01-02T10:00:00Z"),          # no video, unique version-preserving match
               _e("Ghost Song", "Nobody", "NOVID9", "2024-01-03T10:00:00Z")]     # unmatched
    report = import_takeout(s, _raw(entries))
    assert report["matched"] == 2 and report["unmatched"] == 1
    assert report["plays_added"] == 2 and report["events_added"] == 2
    assert report["unmatched_artists"] == {"Nobody": 1}
    assert report["span_days"] >= 2


def test_unknown_video_does_not_borrow_another_videos_identity(store):
    s = _store(store)
    report = import_takeout(s, _raw([
        _e("Pulse", "Klockworks", "OTHERVID", "2024-01-02T10:00:00Z")]))
    assert report["matched"] == 0 and report["unmatched"] == 1
    assert report["plays_added"] == 0 and report["events_added"] == 0


def test_reimport_adds_nothing(store):
    s = _store(store)
    entries = [_e("Suave", "Danny Wabbit", "vidA", "2024-01-01T10:00:00Z")]
    import_takeout(s, _raw(entries))
    report = import_takeout(s, _raw(entries))
    assert report["plays_added"] == 0 and report["events_added"] == 0


def test_disjoint_videos_record_separate_unverified_extents_and_preserve_gap(store):
    from yt_playlist.repos import repair
    s = _store(store)
    february = 1706745600.0
    s.history.record_history_plays(1, february, [('phone-only', 'Today')], source_timezone='UTC')
    reports = [import_takeout(s, _raw([
        _e('Suave', 'Danny Wabbit', 'vidA', f'2024-{month}-01T10:00:00Z'),
        _e('Suave', 'Danny Wabbit', 'vidA', f'2024-{month}-20T10:00:00Z'),
    ])) for month in ('01', '03')]
    imports = list(s.conn.execute('SELECT * FROM takeout_imports ORDER BY id'))
    assert len(imports) == 2 and reports[0]['import_id'] != reports[1]['import_id']
    assert imports[0]['observed_end'] < february < imports[1]['observed_start']
    assert all(not r['account_verified'] and not r['complete'] and r['coverage_start'] is None
               for r in imports)
    assert repair.purge_phantom_history(s.conn) == 0
    assert s.conn.execute("SELECT 1 FROM listening_observation_subjects WHERE identity_key='phone-only'").fetchone()


def test_json_timestamp_loss_is_recorded_and_cannot_authorize_repair(store):
    s = _store(store)
    report = import_takeout(s, _raw([
        _e('Suave', 'Danny Wabbit', 'vidA', '2024-01-01T10:00:00Z'),
        _e('Pulse', 'Klockworks', 'vidB', 'unreadable'),
    ]))
    assert report['matched'] == 1 and report['unparsed_dates'] == 1
    row = s.conn.execute('SELECT * FROM takeout_imports').fetchone()
    assert row['unparsed_dates'] == 1 and not row['complete'] and not row['account_verified']


def test_import_coexists_with_prior_live_day(store):
    s = _store(store)
    # live capture already recorded a play of Suave on 2024-01-01 (different instant: 09:00 UTC,
    # vs. the takeout entry's 10:00 UTC below; 1704103200.0 would be the *same* instant as the
    # takeout entry and wrongly dedupe events_added to 0, defeating the point of this test)
    s.history.record_play_event(1, "suave|danny wabbit", "vidA", 1704099600.0)
    s.history.record_history_plays(1, 1704099600.0, ["suave|danny wabbit"])
    report = import_takeout(s, _raw([_e("Suave", "Danny Wabbit", "vidA", "2024-01-01T10:00:00Z")]))
    assert report["plays_added"] == 0            # same UTC day in the day model
    assert report["events_added"] == 1           # distinct instant in the event stream


def test_no_identity_configured_returns_error_shape(store):
    s = store
    report = import_takeout(s, _raw([]))
    assert report == {"error": "no identity configured"}


def test_seed_discovery_from_unmatched_respects_min_plays(store):
    s = _store(store)
    unmatched = {"Prolific Nobody": 3, "One-Off Nobody": 2}
    n = _seed(s, unmatched, now=1700000000.0)
    assert n == 1
    pool = {a["artist"] for a in s.discovery.get_discovered_artists()}
    assert pool == {"Prolific Nobody"}


def test_seed_discovery_from_unmatched_default_threshold_is_three(store):
    s = _store(store)
    n = _seed(s, {"Exactly Three": 3}, now=1700000000.0)
    assert n == 1
    assert {a["artist"] for a in s.discovery.get_discovered_artists()} == {"Exactly Three"}


def test_seed_discovery_from_unmatched_honors_custom_min_plays(store):
    s = _store(store)
    n = _seed(s, {"Two Plays": 2}, now=1700000000.0, min_plays=2)
    assert n == 1
    assert {a["artist"] for a in s.discovery.get_discovered_artists()} == {"Two Plays"}


def test_seeding_never_clobbers_existing_pool_entries(store):
    # A taste-bridge entry carries rich because/fits; re-seeding the same artist from Takeout would
    # overwrite them with empty fields (upsert clobbers on conflict), so existing names are skipped.
    s = _store(store)
    s.discovery.upsert_discovered_artist("Bridge Artist", 9.5, ["anchor a"], ["Playlist A"], None, 1700000000.0)
    n = _seed(s, {"Bridge Artist": 50, "New Nobody": 5}, now=1700000001.0)
    assert n == 1
    pool = {a["artist"]: a for a in s.discovery.get_discovered_artists()}
    assert set(pool) == {"Bridge Artist", "New Nobody"}
    assert pool["Bridge Artist"]["score"] == 9.5          # untouched, not replaced by play count
    assert pool["Bridge Artist"]["because"] == ["anchor a"]
    assert pool["Bridge Artist"]["fits"] == ["Playlist A"]
    assert s.history.takeout_history_stats()['artists'] == 2


def test_takeout_artist_attribution_survives_reimports_other_sources_and_expiry(store):
    s = _store(store)
    iid = s.accounts.get_accounts()[0].id
    s.discovery.seed_spotify_artists(iid, {'Shared Artist': 4}, 1, import_key='spotify-file')
    s.discovery.upsert_discovered_artist('Model Only', 9, [], [], None, 1, source='spotify_model')
    assert s.history.spotify_history_stats()['artists'] == 1
    import_id = import_takeout(s, '[]')['import_id']
    for _ in range(2):
        seed_discovery_from_unmatched(s, {'Shared Artist': 5}, 2, import_id=import_id)
    assert _seed(s, {'Shared Artist': 5}, now=3) == 0
    rows = s.conn.execute('''SELECT o.kind,o.takeout_import_id,i.account_id
        FROM discovery_artist_sources s JOIN discovery_origins o ON o.id=s.origin_id
        JOIN artists a ON a.id=s.artist_id LEFT JOIN takeout_imports i ON i.id=o.takeout_import_id
        WHERE a.name='Shared Artist' ORDER BY o.id''').fetchall()
    assert [r['kind'] for r in rows] == ['spotify_export', 'takeout_export', 'takeout_export']
    assert all(r['account_id'] == iid for r in rows if r['kind'] == 'takeout_export')
    assert s.history.takeout_history_stats()['artists'] == 1
    assert s.history.spotify_history_stats()['artists'] == 1
    artist_id = s.conn.execute("SELECT id FROM artists WHERE name='Shared Artist'").fetchone()[0]
    s.discovery.repository.delete_pool_entries([], [artist_id], [])
    assert s.history.takeout_history_stats()['artists'] == 1
    assert s.history.spotify_history_stats()['artists'] == 1
    assert not s.conn.execute('PRAGMA foreign_key_check').fetchall()


def test_takeout_known_zero_is_distinct_from_missing_old_attribution(store):
    s = _store(store)
    import_takeout(s, '[]')
    assert s.history.takeout_history_stats()['artists'] is None
    assert _seed(s, {'One Play': 1}) == 0
    assert s.history.takeout_history_stats()['artists'] == 0


def test_takeout_artist_seeding_requires_a_real_import(store):
    s = _store(store)
    with pytest.raises(sqlite3.IntegrityError):
        seed_discovery_from_unmatched(s, {'Not Imported': 3}, 1, import_id=99999)
    assert s.discovery.get_discovered_artists() == []
