"""Exercise recurring history repair using original receipts and later catalog facts."""
import json

from tests.check_periodic_catalog_finalization_review import periodic_once
from yt_playlist.core.store import Store
from yt_playlist.library.spotify_data import import_spotify_data


def receipts(store):
    return [tuple(row) for row in store.conn.execute(
        'SELECT account_id,track_uri,ended_at,event_id FROM spotify_history_listens '
        'ORDER BY ended_at,track_uri')]


def events(store):
    return [tuple(row) for row in store.conn.execute(
        'SELECT identity_key,played_at FROM play_event_subjects ORDER BY played_at,identity_key')]


def test_real_periodic_history_repair_preserves_partial_results_and_uses_later_evidence(
        file_backed_store, monkeypatch, record_property, caplog):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    raw = json.dumps([{'ts': f'2024-01-{day:02}T10:00:00Z', 'ms_played': 180000,
        'master_metadata_track_name': title, 'master_metadata_album_artist_name': artist,
        'spotify_track_uri': 'spotify:track:' + uri} for day, title, artist, uri in (
            (1, 'Early song', 'Early artist', 'early'),
            (2, 'Later song', 'Later artist', 'later'),
            (3, 'Later song', 'Later artist', 'later'))])
    imported = import_spotify_data(store, raw)
    initial = receipts(store)
    assert imported['unmatched'] == 3 and imported['events_added'] == 0
    assert len(initial) == 3 and all(row[3] is None for row in initial)
    cold = periodic_once(store, monkeypatch, 'history reconciliation')
    assert receipts(store) == initial and events(store) == []
    store.tracks.observe_track('later', 'Later song', 'Later artist', duration_s=180)
    later_key = store.tracks.identity_key_for_video('later')
    assert later_key not in store.rec_query.library_keys()
    warm = periodic_once(store, monkeypatch, 'history reconciliation')
    partial, partial_events = receipts(store), events(store)
    record_property('import_report', imported)
    record_property('initial_receipts', initial)
    record_property('cold_and_warm_phases', [cold, warm])
    record_property('partial_receipts', partial)
    record_property('partial_events', partial_events)
    assert partial[0] == initial[0]
    assert all(row[3] is not None for row in partial[1:])
    assert partial_events == [(later_key, row[2]) for row in initial[1:]]
    assert later_key in store.rec_query.library_keys()

    store.conn.close()
    reopened = Store(store._db_path)
    try:
        reopened.init_schema()
        assert receipts(reopened) == partial and events(reopened) == partial_events
        idle = periodic_once(reopened, monkeypatch, 'history reconciliation')
        assert receipts(reopened) == partial and events(reopened) == partial_events
        reopened.tracks.observe_track('early', 'Early song', 'Early artist', duration_s=180)
        early_key = reopened.tracks.identity_key_for_video('early')
        assert early_key not in reopened.rec_query.library_keys()
        recovered = periodic_once(reopened, monkeypatch, 'history reconciliation')
        final_receipts, final_events = receipts(reopened), events(reopened)
        record_property('entry_point', 'RecWorker.start_ticker -> actual history-reconciliation periodic registration -> History.reconcile_spotify -> real catalog matcher -> original dated event/receipt publication')
        record_property('reopened_and_recovered_phases', [idle, recovered])
        record_property('final_receipts', final_receipts)
        record_property('final_events', final_events)
        failures = [row.getMessage() for row in caplog.records if row.exc_info and row.levelno >= 30]
        record_property('worker_failures', failures)
        assert [row[:3] for row in final_receipts] == [row[:3] for row in initial]
        assert all(row[3] is not None for row in final_receipts)
        assert final_receipts[1:] == partial[1:]
        assert final_events == [(early_key, initial[0][2]), *partial_events]
        assert early_key in reopened.rec_query.library_keys()
        assert reopened.history.repository.spotify_receipt_counts() == {account: 3}
        for result in (cold, warm, idle, recovered):
            assert not result['errors']
            assert result['turns'] and all(row[1:3] == (1, True) for row in result['turns'])
            assert all(row[1:3] == (0, True) for row in result['publications'])
        assert warm['publications'] and recovered['publications']
        assert not failures, failures
    finally:
        reopened.conn.close()
