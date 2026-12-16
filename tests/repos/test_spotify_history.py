"""Imported history remains attributable across sources and repeat videos."""
import json

import pytest

from yt_playlist.library.spotify_data import import_spotify_data
from yt_playlist.rec import graduation, rec_params, transient


def test_unmatched_interest_accumulates_once_across_overlapping_files(store):
    iid = store.accounts.upsert_account('main', None, True)

    def payload(days):
        return json.dumps([{'ts': f'2024-01-{day:02}T10:00:00Z', 'ms_played': 180000,
                           'master_metadata_track_name': 'Unknown',
                           'master_metadata_album_artist_name': 'Unmatched',
                           'spotify_track_uri': 'spotify:track:x'} for day in days])

    import_spotify_data(store, payload([1, 2]))
    report = import_spotify_data(store, payload([2, 3]))
    assert report['unmatched_artists'] == {'Unmatched': 3}
    assert report['listens_added'] == 1
    assert store.discovery.seed_spotify_artists(iid, report['unmatched_artists'], 100) == 1
    assert import_spotify_data(store, payload([1, 2, 3]))['listens_added'] == 0
    assert store.history.spotify_unmatched_artists(iid) == {'Unmatched': 3}
    store.tracks.upsert_track('yt', 'Unknown', 'Unmatched', None, 180)
    matched = import_spotify_data(store, payload([1, 2, 3]))
    assert matched['events_added'] == 0 and matched['unmatched_artists'] == {}
    assert store.history.spotify_history_stats()['events'] == 3
    detail = store.tracks.track_detail('yt')
    ledger, _ = store.tracks.repository.track_play_ledger(detail['recording_id'])
    assert sum(1 for row in ledger if row['kind'] == 'play') == 3


@pytest.mark.parametrize('source', ['spotify', 'spotify_export', 'takeout'])
def test_imported_listening_learns_saved_preferences_without_double_counting_shared_plays(store, source):
    iid = store.accounts.upsert_account('main', None, True)
    tid = store.tracks.upsert_track('yt', 'Song', 'Artist', None, 180)
    store.tracks.set_track_genre(tid, 'Techno')
    key = store.tracks.identity_key_for_video('yt')
    now = 1700000000
    rec_params.set_param(store, 'source_w_play', 1.0)
    rec_params.set_param(store, 'theme_threshold', 0.2)
    store.history.import_listening_events(iid, [(key, None, now)], source=source)
    leans = transient.play_facet_leans(store, now)
    assert leans
    graduation.graduate_play_exposure(store, now)
    weights = store.rec_model.get_weights(now=now)
    assert weights and all(weight > 1.0 for weight in weights.values())
    themes = {axis: store.rec_signals.get_theme(axis) for axis in leans}
    # Another import of the same occurrence must not amplify its evidence or learning.
    store.history.import_listening_events(iid, [(key, None, now)],
        source='takeout' if source != 'takeout' else 'spotify_export')
    assert store.history.recent_plays_with_ts() == [(key, float(now))]
    assert transient.play_facet_leans(store, now) == leans
    graduation.graduate_play_exposure(store, now)
    assert store.rec_model.get_weights(now=now) == weights
    assert {axis: store.rec_signals.get_theme(axis) for axis in leans} == themes


def test_history_summary_counts_shared_events_for_each_import_source(store):
    iid = store.accounts.upsert_account('main', None, True)
    shared = ('shared', None, 1700000000)
    spotify_only = ('spotify-only', None, 1700000100)
    store.history.import_listening_events(iid, [shared, spotify_only], source='spotify_export')
    store.history.import_listening_events(iid, [shared], source='takeout')
    assert store.history.spotify_history_stats()['events'] == 2
    assert store.history.takeout_history_stats()['events'] == 1
