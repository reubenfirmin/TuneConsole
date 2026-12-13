"""Tests for Task 8: transient facet leans wired into _axis_weights_for / explore_for_you."""
from yt_playlist.rec import score_weights, surfaces
from tests import model_support
from tests.repository_mock_support import no_database, transient_store
from yt_playlist.util.matching import identity_key


def test_axis_overlay_lowers_disfavored_facet(transient_store):
    store = transient_store
    ka, kb = identity_key("House One", "DJ A"), identity_key("Jazz One", "Sax B")
    store.rec_query.track_genres.return_value = {ka: 'deep house', kb: 'jazz'}
    store.rec_query.track_artists.return_value = {ka: 'DJ A', kb: 'Sax B'}
    store.genres.feature_axes.return_value = {
        'deep house': ('house', 'deep house'), 'jazz': ('jazz', None)}
    store.rec_signals.recent_mood_events.return_value = [(10., -2, [ka])]
    mult = score_weights._axis_weights_for(store, [ka, kb], now=10.0)
    assert mult is not None and mult[ka] < mult[kb]            # house ranked below jazz


def test_axis_weights_none_when_fully_neutral(transient_store):
    store = transient_store
    k = identity_key("T", "A")
    assert score_weights._axis_weights_for(store, [k], now=10.0) is None   # no weights, no leans


def test_explore_lane_respects_transient_facet_lean(store):
    from yt_playlist.rec import embed
    iid = store.accounts.upsert_account("main", None, True)
    house, jazz = [], []
    for i in range(6):
        h = store.tracks.upsert_track(f"h{i}", f"H{i}", f"DJ{i}", None, None); store.tracks.set_track_genre(h, "deep house"); house.append(h)
        j = store.tracks.upsert_track(f"j{i}", f"J{i}", f"Sx{i}", None, None); store.tracks.set_track_genre(j, "jazz"); jazz.append(j)
    store.playlists.set_playlist_tracks(store.playlists.upsert_playlist(iid, "P", "P", 12, "h", 0.0), house + jazz)
    model_support.build_track_model(store, dim=4)           # neither artist is "familiar" (no plays)
    for i in range(6):
        store.rec_signals.record_mood([identity_key(f"H{i}", f"DJ{i}")], -2, now=10.0)   # "less house", a lot
    ex = surfaces.explore_for_you(store, now=10.0, limit=12)
    assert ex and ex[0].artist.startswith("Sx")            # jazz tops; house is disfavored right now
