import pytest

from yt_playlist.util import genre_map
from yt_playlist.rec import actions, embed, graduation, rec_params, scoring, surfaces, taste_analysis
from tests import model_support
from yt_playlist.util import duration
from yt_playlist.core.store import Store


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    """Recommendation checks do not construct an HTTP application."""


def test_wheelhouse_excludes_play_recency_lane(store):
    """Wheelhouse is the taste/genre model, not play-recency: a high-play dormant track that isn't
    a deep cut or taste neighbour must NOT surface in for_you (it belongs to Comfort Listening)."""
    iid = store.accounts.upsert_account("main", None, True)
    store.tracks.upsert_track("v1", "Gem", "X", None, None)         # key "gem|x": played a lot, then dormant
    store.tracks.upsert_track("v2", "Bench", "X", None, None)       # X's never-played track -> X's deep cut
    day = 86400.0
    now = 200 * day
    for d in (120, 100, 80, 60):                              # 4 plays, last 60 days ago
        store.history.record_history_plays(iid, now - d * day, ["gem|x"], source_timezone="UTC")

    # Bench (never played) is X's deep cut, so Gem isn't; with no playlists Gem isn't a neighbour
    # either. Wheelhouse must not resurface Gem on play-recency alone.
    assert "Gem" not in {i.title for i in surfaces.for_you(store, now=now, limit=10)}
    # ...but Comfort Listening is exactly where it belongs.
    assert "Gem" in {i.title for i in surfaces.comfort_listening(store, now=now, limit=10)}


def test_comfort_listening_excludes_recent_favorites(store):
    """A recent favorite is ineligible even when it has as many plays as an old one."""
    iid = store.accounts.upsert_account("main", None, True)
    store.tracks.upsert_track("v1", "Old Favorite", "X", None, None)
    store.tracks.upsert_track("v2", "Recent Favorite", "X", None, None)
    day = 86400.0
    now = 400 * day
    for d in (300, 250, 200, 150, 90):                       # 5 plays, last 90 days ago
        store.history.record_history_plays(iid, now - d * day, ["old favorite|x"], source_timezone="UTC")
    for d in (20, 15, 10, 5, 1):                             # 5 plays, last yesterday
        store.history.record_history_plays(iid, now - d * day, ["recent favorite|x"], source_timezone="UTC")

    items = surfaces.comfort_listening(store, now=now, limit=10)
    titles = [i.title for i in items]
    assert titles == ["Old Favorite"]
    assert all(i.lane == "comfort" for i in items)


def test_comfort_listening_excludes_never_and_barely_played(store):
    """Comfort is grounded in real rotation: never-played and below-min_plays tracks don't show."""
    iid = store.accounts.upsert_account("main", None, True)
    store.tracks.upsert_track("v1", "Never", "X", None, None)       # zero plays
    store.tracks.upsert_track("v2", "Barely", "X", None, None)      # one play, below default min_plays=4
    store.tracks.upsert_track("v3", "Worn", "X", None, None)        # 5 plays
    day = 86400.0
    now = 400 * day
    store.history.record_history_plays(iid, now - 50 * day, ["barely|x"], source_timezone="UTC")
    for d in (200, 150, 100, 80, 60):
        store.history.record_history_plays(iid, now - d * day, ["worn|x"], source_timezone="UTC")

    titles = {i.title for i in surfaces.comfort_listening(store, now=now, limit=10)}
    assert "Worn" in titles
    assert "Never" not in titles
    assert "Barely" not in titles


def test_for_you_genre_suppression_reduces_that_family(store):
    """Per-genre weights re-rank for_you: muting a family yields fewer of its tracks than favoring it."""
    iid = store.accounts.upsert_account("main", None, True)
    techno = [store.tracks.upsert_track(f"t{i}", f"T{i}", "TechnoBand", None, None) for i in range(6)]
    folk = [store.tracks.upsert_track(f"f{i}", f"F{i}", "FolkBand", None, None) for i in range(6)]
    store.playlists.set_playlist_tracks(store.playlists.upsert_playlist(iid, "PT", "Techno", 6, "h", 0.0), techno)
    store.playlists.set_playlist_tracks(store.playlists.upsert_playlist(iid, "PF", "Folk", 6, "h2", 0.0), folk)
    store.history.record_history_plays(iid, 1.0, ["t0|technoband"], source_timezone="UTC")
    store.history.record_history_plays(iid, 1.0, ["f0|folkband"], source_timezone="UTC")
    for t in techno:
        store.tracks.set_track_genre(t, "Techno")
    for f in folk:
        store.tracks.set_track_genre(f, "Folk")
    model_support.build_track_model(store, dim=4)  # 12 tracks; build needs len(keys) >= dim + 5
    fam = genre_map.family("Folk")

    def folk_count():
        return sum(1 for i in surfaces.for_you(store, now=1000.0, limit=6) if i.artist == "FolkBand")

    store.rec_model.set_weight(f"genre:{fam}", 2.0, lo=0.0, hi=2.0)       # favor folk
    boosted = folk_count()
    store.rec_model.set_weight(f"genre:{fam}", 0.0, lo=0.0, hi=2.0)       # mute folk
    suppressed = folk_count()
    assert boosted > suppressed


def test_comfort_candidates_require_a_full_listening_rest(store):
    """Recent heavy rotation cannot qualify through a high play count."""
    iid = store.accounts.upsert_account("main", None, True)
    store.tracks.upsert_track("v1", "Dormant", "X", None, None)        # key "dormant|x"
    store.tracks.upsert_track("v2", "HeavyRecent", "X", None, None)    # key "heavyrecent|x"
    store.tracks.upsert_track("v3", "Barely", "X", None, None)         # key "barely|x"
    day = 86400.0
    now = 400 * day + day / 2  # Coarse observations use a noon date key.
    for d in (300, 250, 200, 120):                              # 4 plays, last 120d ago -> factor 1.0
        store.history.record_history_plays(iid, now - d * day, ["dormant|x"], source_timezone="UTC")
    for d in (40, 35, 30, 25, 20, 15, 10, 1):                  # 8 plays, last yesterday -> factor ~1/30
        store.history.record_history_plays(iid, now - d * day, ["heavyrecent|x"], source_timezone="UTC")
    store.history.record_history_plays(iid, now - 10 * day, ["barely|x"], source_timezone="UTC")

    res = store.rec_candidates.comfort_candidates(now=now, min_plays=4, recency_full_days=30, limit=10)
    titles = [r["title"] for r in res]
    assert titles == ["Dormant"]
    # Imported dates have no exact playback time; use the conservative day end.
    assert res[0]["plays"] == 4 and res[0]["last_played"] == now - 119 * day


def test_for_you_blends_real_signals_with_reasons(store):
    iid = store.accounts.upsert_account("main", None, True)
    # Artist you play a lot: "Hit" played, "Neglected" not -> a deep cut
    hit = store.tracks.upsert_track("v1", "Hit", "Fav", None, None)        # key "hit|fav"
    store.tracks.upsert_track("v2", "Neglected", "Fav", None, None)        # key "neglected|fav"
    # A neighbour that co-occurs in a playlist with your most-played track
    nb = store.tracks.upsert_track("v3", "Neighbour", "Other", None, None)  # key "neighbour|other"
    pl = store.playlists.upsert_playlist(iid, "PL1", "Mix", 2, "h", 0.0)
    store.playlists.set_playlist_tracks(pl, [hit, nb])
    now = 1000.0
    store.history.record_history_plays(iid, now - 100, ["hit|fav"], source_timezone="UTC")
    store.history.record_history_plays(iid, now - 50, ["hit|fav"], source_timezone="UTC")

    items = surfaces.for_you(store, now=now, limit=10)
    titles = {i.title for i in items}

    assert "Neglected" in titles          # deep cut from an artist you play
    assert "Neighbour" in titles          # shares a playlist with your most-played
    assert "Hit" not in titles            # your already-played seed isn't recommended back
    assert all(i.reason for i in items)   # every rec explains itself


def test_local_only_recording_keeps_playback_source_in_home_and_completion(store, tmp_path):
    from yt_playlist.library.local_music import file_revision

    account = store.accounts.upsert_account('main', None, True)
    anchor = store.tracks.upsert_track('anchor-video', 'Anchor', 'Artist', None, 180)
    path = tmp_path / 'forgotten.mp3'
    path.write_bytes(b'local audio fixture')
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True}},
        'files': {'file-without-prefix': {'root': str(tmp_path), 'file': path.name,
            'revision': file_revision(path.stat()), 'title': 'Forgotten', 'artist': 'Artist',
            'duration': 180, 'tagged': True}}}, 1)
    local = store.conn.execute("SELECT s.id,s.recording_id,r.identity_key FROM track_sources s "
        "JOIN recordings r ON r.id=s.recording_id WHERE s.local_id='file-without-prefix'").fetchone()
    target = store.playlists.upsert_playlist(account, 'TARGET', 'Target', 1, 'target', 1)
    shared = store.playlists.upsert_playlist(account, 'SHARED', 'Shared', 2, 'shared', 1)
    store.playlists.set_playlist_tracks(target, [anchor])
    store.playlists.set_playlist_tracks(shared, [anchor, local['id']])
    store.tracks.set_track_genre(anchor, 'Rock')
    store.tracks.set_track_genre(local['id'], 'Rock')
    store.history.record_history_plays(account, 1000, ['anchor|artist'], source_timezone='UTC')
    store.history.record_history_plays(account, 2000, ['anchor|artist'], source_timezone='UTC')

    pools = (store.rec_candidates.more_like_rotation(), store.rec_candidates.deep_cuts(),
             store.rec_candidates.complete_playlist(target))
    for pool in pools:
        candidate = next(row for row in pool if row['key'] == local['identity_key'])
        assert (candidate['video_id'], candidate['local_id'], candidate['recording_id']) == (
            None, 'file-without-prefix', local['recording_id'])
        assert candidate['title'] == 'Forgotten'
    item = next(item for item in surfaces.for_you(store, now=3000, limit=10)
                if item.key == local['identity_key'])
    assert (item.video_id, item.local_id, item.recording_id) == (
        None, 'file-without-prefix', local['recording_id'])
    completion = next(item for item in surfaces.complete_playlist(store, target, limit=10)
                      if item.key == local['identity_key'])
    assert (completion.video_id, completion.local_id, completion.recording_id) == (
        None, 'file-without-prefix', local['recording_id'])


def test_for_you_never_empty_without_history_depth(store):
    """The day-one failure that shipped empty: a normal library must still yield recs."""
    iid = store.accounts.upsert_account("main", None, True)
    a = store.tracks.upsert_track("v1", "Played", "Band", None, None)     # key "played|band"
    store.tracks.upsert_track("v2", "Bench", "Band", None, None)          # neglected by same artist
    store.playlists.set_playlist_tracks(store.playlists.upsert_playlist(iid, "PL", "P", 1, "h", 0.0), [a])
    now = 1000.0
    store.history.record_history_plays(iid, now - 60, ["played|band"], source_timezone="UTC")
    store.history.record_history_plays(iid, now - 30, ["played|band"], source_timezone="UTC")

    items = surfaces.for_you(store, now=now, limit=10)
    assert items, "for_you must not be empty on a fresh library with plays"


def test_rotate_sample_is_stable_per_epoch_then_changes(store):
    """A list card holds its content within an epoch, and reseeds to a different slice the next one."""
    items = list(range(40))
    e0a = surfaces.rotate_sample(items, 12, epoch=0)
    e0b = surfaces.rotate_sample(items, 12, epoch=0)
    e1 = surfaces.rotate_sample(items, 12, epoch=1)
    assert e0a == e0b                      # same epoch -> identical (the "refresh twice = same" rule)
    assert e0a != e1                       # next epoch -> a fresh random slice
    assert len(e0a) == 12 and set(e0a) <= set(items)
    assert surfaces.rotate_sample([1, 2, 3], 12, epoch=5) == [1, 2, 3]   # pool smaller than card: as-is


def test_rotate_page_advances_and_wraps(store):
    """A grid card pages forward each epoch and wraps once the pool is exhausted (rotate, not empty)."""
    items = list(range(10))
    assert surfaces.rotate_page(items, 4, epoch=0) == [0, 1, 2, 3]
    assert surfaces.rotate_page(items, 4, epoch=1) == [4, 5, 6, 7]
    assert surfaces.rotate_page(items, 4, epoch=2) == [8, 9, 0, 1]      # wraps through the end
    assert surfaces.rotate_page([], 4, epoch=3) == []


def test_taste_sample_is_a_rotating_slice_not_the_top_n(monkeypatch):
    """The Taste page's 'refresh sample' must show a *random slice* of matching tracks: each refresh
    a new set (even with knobs unchanged), drawn from beyond the deterministic top-N."""
    from random import Random
    from types import SimpleNamespace
    from unittest.mock import Mock

    store = object()
    now = 1000.0
    pool = [SimpleNamespace(key=f'deep-{n}') for n in range(30)]
    ranked = Mock(return_value=pool)
    monkeypatch.setattr(surfaces, 'for_you', ranked)
    monkeypatch.setattr(surfaces.random, 'sample', Random(42).sample)
    runs = [tuple(i.key for i in surfaces.taste_sample(store, now, limit=8)) for _ in range(15)]
    assert ranked.call_count == 15
    ranked.assert_called_with(store, now, limit=64, include_traces=True)
    assert all(len(set(r)) == 8 for r in runs)         # a full, deduped slice every refresh
    assert all(list(r) == sorted(r, key=lambda key: int(key.split('-')[1])) for r in runs)
    assert all(set(r) <= {item.key for item in pool} for r in runs)
    assert len(set(runs)) > 1                           # refresh yields a new set, not the same top-8
    union = {k for r in runs for k in r}
    assert len(union) > 8                               # samples reach beyond a fixed top-8


def test_complete_playlist_suggests_fitting_owned_tracks(store):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.tracks.upsert_track("v1", "Anchor", "Band", None, None)      # in the target playlist
    b = store.tracks.upsert_track("v2", "Bonus", "Band", None, None)       # same artist, not in target
    c = store.tracks.upsert_track("v3", "Cooc", "Other", None, None)       # co-occurs with anchor elsewhere
    for tid in (a, b, c):
        store.tracks.set_track_genre(tid, "Techno")
    target = store.playlists.upsert_playlist(iid, "PT", "Target", 1, "h", 0.0)
    store.playlists.set_playlist_tracks(target, [a])
    other = store.playlists.upsert_playlist(iid, "PO", "Other", 3, "h2", 0.0)
    store.playlists.set_playlist_tracks(other, [a, b, c])                     # anchor co-occurs with b and c here

    items = surfaces.complete_playlist(store, target, limit=10)
    titles = {i.title for i in items}

    assert "Bonus" in titles          # same artist as a member
    assert "Cooc" not in titles       # playlist overlap alone is deliberately not eligibility
    assert "Anchor" not in titles     # already in the playlist
    assert all(i.reason for i in items)


def test_complete_playlist_rejects_genreless_related_artist_candidate(store, monkeypatch):
    from yt_playlist.rec import artist_model

    iid = store.accounts.upsert_account("main", None, True)
    seed = store.tracks.upsert_track("v1", "Anchor", "Seed Artist", None, None)
    store.tracks.set_track_genre(seed, 'Techno')
    store.tracks.upsert_track("v2", "Candidate", "Other Artist", None, None)
    compatible = store.tracks.upsert_track("v3", "Compatible", "Other Artist", None, None)
    store.tracks.set_track_genre(compatible, 'Techno')
    target = store.playlists.upsert_playlist(iid, "PT", "Target", 1, "h", 0.0)
    store.playlists.set_playlist_tracks(target, [seed])
    calls = []

    def candidates(store, seeds, **kwargs):
        calls.append(set(seeds))
        return [{'key': 'candidate|other artist', 'title': 'Candidate', 'artist': 'Other Artist',
                 'video_id': 'v2', 'genre': '', 'artist_score': 1.0},
                {'key': 'compatible|other artist', 'title': 'Compatible', 'artist': 'Other Artist',
                 'video_id': 'v3', 'genre': 'Techno', 'artist_score': 0.5}]

    monkeypatch.setattr(artist_model, 'artist_track_candidates', candidates)
    monkeypatch.setattr(artist_model, 'ranked_artist_neighbors', lambda *args, **kwargs: [
        artist_model.ArtistNeighbor(store.artists.key('Other Artist'), .9, {'content': .9}, None)])

    items = surfaces.complete_playlist(store, target, limit=4)

    assert calls == [{store.artists.key('Seed Artist')}]
    assert [item.key for item in items] == ['compatible|other artist']


def test_completion_uses_provider_only_artist_evidence_and_retains_genre_eligibility(store):
    from tests.conftest import FakeClient
    from yt_playlist.library.suggestion_composition import suggestions

    account = store.accounts.upsert_account('main', None, True)
    entries = []
    for video, name, channel, genre in [('seed', 'Seed', 'UCseed0000', 'Techno'),
                                         ('peer', 'Peer', 'UCpeer0000', 'Techno'),
                                         ('other', 'Peer', 'UCother000', 'Jazz')]:
        entry = store.tracks.upsert_track(video, video, name, None, 200, credits=[{'name': name, 'id': channel}])
        store.tracks.set_track_genre(entry, genre)
        entries.append(entry)
    library = store.playlists.upsert_playlist(account, 'ALL', 'Library', 3, '', 1)
    target = store.playlists.upsert_playlist(account, 'SUBSET', 'Target', 1, '', 1)
    store.playlists.set_playlist_tracks(library, entries)
    store.playlists.set_playlist_tracks(target, entries[:1])
    page = {'related': {'results': [{'title': 'Peer', 'browseId': channel}
                                     for channel in ('UCother000', 'UCpeer0000')]}}
    service = suggestions(store, None, lambda: {1: FakeClient(artists={'UCseed0000': page})})
    result = service.completion(target, 1000)['suggestions']
    assert [row.video_id for row in result] == ['peer']
    channel = store.artists.provider_identity('UCpeer0000')
    assert result[0].trace['artist_sources'][store.artists.key(channel)]['youtube'] > .7


def test_take_action_auth_and_cleanup_no_sync(store):
    iid = store.accounts.upsert_account("main", None, True)
    store.playlists.upsert_playlist(iid, "PLEMPTY", "Empties", 0, "h", 0.0)   # empty playlist
    actions.refresh_cleanup(store, now=1000.0)      # worker/cleanup-page materialize the cached summary

    items = actions.take_action(store, now=1000.0, auth_expired={iid: "main"})

    kinds = [i.kind for i in items]
    assert "sync" not in kinds                       # sync nudge now lives in the Sync card
    assert kinds[0] == "auth"
    assert "Sign in to YouTube Music (main)" in items[0].title
    assert any(i.kind == "cleanup" and i.cta_href == "/cleanup" for i in items)


def test_take_action_empty_when_clean(store):
    store.accounts.upsert_account("main", None, True)
    assert actions.take_action(store, now=1000.0, auth_expired={}) == []


def test_take_action_has_no_manual_enrich_nag(store):
    """The Take-Action triage no longer emits manual-enrichment nag cards (removed in favor of the
    background auto-enrich worker)."""
    iid = store.accounts.upsert_account("main", None, True)
    ts = [store.tracks.upsert_track(f"h{i}", f"H{i}", "HA", None, None) for i in range(6)]   # all gappy
    php = store.playlists.upsert_playlist(iid, "PH", "Hot List", 6, "h", 0.0, "http://t/hot.jpg")
    store.playlists.set_playlist_tracks(php, ts)
    store.history.record_history_plays(iid, 1.0, ["h0|ha"], source_timezone="UTC")
    items = actions.take_action(store, now=1000.0, auth_expired={})
    assert not [i for i in items if i.kind == "enrich"]


def test_sync_status_never_synced(store):
    st = actions.sync_status(store, now=1000.0)
    assert st.last_synced_ago is None and st.stale and st.message


def test_sync_status_recent_is_not_stale(store):
    store.settings.set_setting("last_sync_at", "1000.0")
    st = actions.sync_status(store, now=1000.0 + 60)
    assert st.stale is False and st.message is None and st.last_synced_ago


def test_ago_granularity():
    # Sub-hour ages must report minutes, not collapse to "just now" (a 19-min-old sync
    # showing "just now" was misleading).
    assert duration.ago(30) == "just now"            # under a minute
    assert duration.ago(60) == "1 minute ago"
    assert duration.ago(19 * 60) == "19 minutes ago"
    assert duration.ago(3600) == "1 hour ago"
    assert duration.ago(2 * 3600) == "2 hours ago"
    assert duration.ago(86400) == "1 day ago"


def test_sync_status_over_24h_is_stale(store):
    store.settings.set_setting("last_sync_at", "1000.0")
    st = actions.sync_status(store, now=1000.0 + 25 * 3600)
    assert st.stale is True and st.message


def test_sync_status_urgent_when_drifting(store):
    store.settings.set_setting("last_sync_at", str(1000.0))
    assert actions.sync_status(store, 1000.0 + 3600).urgent is False
    mild = actions.sync_status(store, 1000.0 + actions.SYNC_STALE_S + 3600)
    assert mild.stale is True and mild.urgent is False
    bad = actions.sync_status(store, 1000.0 + actions.SYNC_STALE_S + 5 * 86400)
    assert bad.stale is True and bad.urgent is True and "drifting" in bad.message


def _seed_two_eras(store):
    """6 nineties + 6 noughties tracks, one playlist each, model built. Returns iid."""
    iid = store.accounts.upsert_account("main", None, True)
    nineties = [store.tracks.upsert_track(f"n{i}", f"N{i}", f"NB{i}", None, None) for i in range(6)]
    noughts = [store.tracks.upsert_track(f"o{i}", f"O{i}", f"OB{i}", None, None) for i in range(6)]
    for t in nineties:
        store.tracks.set_track_year(t, "1995")
    for t in noughts:
        store.tracks.set_track_year(t, "2005")
    store.playlists.set_playlist_tracks(store.playlists.upsert_playlist(iid, "PN", "Nineties", 6, "h", 0.0), nineties)
    store.playlists.set_playlist_tracks(store.playlists.upsert_playlist(iid, "PO", "Noughts", 6, "h2", 0.0), noughts)
    store.history.record_history_plays(iid, 1.0, ["n0|nb0"], source_timezone="UTC")
    store.history.record_history_plays(iid, 1.0, ["o0|ob0"], source_timezone="UTC")
    model_support.build_track_model(store, dim=4)
    return iid


def test_for_you_era_suppression_reduces_that_decade(store):
    _seed_two_eras(store)

    def nineties_count():
        return sum(1 for i in surfaces.for_you(store, now=1000.0, limit=6)
                   if i.title.startswith("N"))

    store.rec_model.set_weight("era:1990", 2.0, lo=0.0, hi=2.0)      # favor the 90s
    boosted = nineties_count()
    store.rec_model.set_weight("era:1990", 0.0, lo=0.0, hi=2.0)      # mute the 90s
    suppressed = nineties_count()
    assert boosted > suppressed


def test_for_you_artist_boost_lifts_that_artist(store):
    _seed_two_eras(store)

    def nb0_count():
        return sum(1 for i in surfaces.for_you(store, now=1000.0, limit=6) if i.artist == "NB0")
    store.rec_model.set_weight("artist:NB0", 2.0, lo=0.0, hi=2.0)
    boosted = nb0_count()
    store.rec_model.set_weight("artist:NB0", 0.0, lo=0.0, hi=2.0)
    suppressed = nb0_count()
    assert boosted >= suppressed
    assert boosted >= 1


def test_axis_adjusted_scores_neutral_is_noop(store):
    scores = {"a": 0.5, "b": 0.4}
    assert scoring.axis_adjusted_scores(scores, {"a": 1.0, "b": 1.0}) == scores
    assert scoring._axis_weights_for(store, ["a", "b"]) is None   # nothing stored -> neutral


def test_complete_playlist_caps_flooding_artist_on_eclectic_playlist(store):
    """An eclectic playlist (many artists) shouldn't get flooded by one artist's big catalog: the
    '529 repeats' bug, where a 12-track/10-artist playlist returned 9 tracks by one band."""
    from collections import Counter
    iid = store.accounts.upsert_account("main", None, True)
    # "WL" has a big catalog; 9 other artists have a couple tracks each
    wl = [store.tracks.upsert_track(f"wl{i}", f"WL song {i}", "WL", None, None) for i in range(11)]
    others = {}
    for n in range(9):
        a = f"Art{n}"
        others[a] = [store.tracks.upsert_track(f"a{n}_{i}", f"{a} song {i}", a, None, None) for i in range(2)]
    for tid in wl + [t for ts in others.values() for t in ts]:
        store.tracks.set_track_genre(tid, "Techno")
    # eclectic target: 1 WL + 1 from each of the 9 others -> 10 distinct artists
    target = store.playlists.upsert_playlist(iid, "PT", "Eclectic", 10, "h", 0.0)
    store.playlists.set_playlist_tracks(target, [wl[0]] + [others[a][0] for a in others])
    # a big co-occurrence playlist so the rest are candidates (deterministic fallback path; no vectors)
    store.playlists.set_playlist_tracks(store.playlists.upsert_playlist(iid, "PO", "All", 29, "h2", 0.0),
                              wl + [t for ts in others.values() for t in ts])

    items = surfaces.complete_playlist(store, target, limit=12)
    by_artist = Counter(i.artist for i in items)
    assert by_artist.get("WL", 0) <= 2     # the big-catalog artist no longer floods (was ~9)
    assert len(by_artist) >= 4             # eclectic variety preserved
    assert len({i.artist for i in items[:4]}) == 4  # first round deals one card per artist


def test_playlist_facets_groups_genres_eras_tracks(store):
    """The transient feedback panel needs the mix's facets (genres/eras/tracks) + the keys to tilt."""
    iid = store.accounts.upsert_account("main", None, True)
    a = store.tracks.upsert_track("v1", "SongA", "ArtA", None, None); store.tracks.set_track_genre(a, "Techno"); store.tracks.set_track_year(a, "1995")
    b = store.tracks.upsert_track("v2", "SongB", "ArtB", None, None); store.tracks.set_track_genre(b, "Techno"); store.tracks.set_track_year(b, "2005")
    c = store.tracks.upsert_track("v3", "SongC", "ArtC", None, None); store.tracks.set_track_genre(c, "Folk"); store.tracks.set_track_year(c, "1995")
    pid = store.playlists.upsert_playlist(iid, "PL", "Mix", 3, "h", 0.0)
    store.playlists.set_playlist_tracks(pid, [a, b, c])

    f = taste_analysis.playlist_facets(store, pid)
    gnames = {g["name"] for g in f["genres"]}
    assert genre_map.family("Techno") in gnames and genre_map.family("Folk") in gnames
    assert {"1990", "2000"} <= {e["name"] for e in f["eras"]}
    assert {t["title"] for t in f["tracks"]} == {"SongA", "SongB", "SongC"}
    techno = next(g for g in f["genres"] if g["name"] == genre_map.family("Techno"))
    assert len(techno["keys"]) == 2            # both techno tracks' keys, to tilt that subset


def _seed_pl(store, iid, ytm, title, n, now, played_at=None, group=None, play_each_at=None):
    """Make a library playlist of `n` tracks, optionally with play history.

    play_each_at: list aligned to the n tracks, play_each_at[i] is when track i was last played
                  (None entry = that track was never played). One snapshot per played track.
    played_at:    legacy shorthand, play just the *first* track at this time (the rest never played).
    """
    from yt_playlist.util.matching import identity_key
    keys, tids = [], []
    for i in range(n):
        t, a = f"{ytm} song {i}", f"{ytm} artist"
        tids.append(store.tracks.upsert_track(f"v_{ytm}_{i}", t, a, None, None))
        keys.append(identity_key(t, a))
    pid = store.playlists.upsert_playlist(iid, ytm, title, n, f"h_{ytm}", now)
    store.playlists.set_playlist_tracks(pid, tids)
    if group:
        store.playlists.set_playlist_group(ytm, group)
        if group == "Generated":
            store.playlists.mark_generated_playlist(ytm)
    if played_at is not None:
        store.history.record_play_event(iid, keys[0], f"v_{ytm}_0", played_at, source_timezone="UTC")
    for k, ts in zip(keys, play_each_at or []):
        if ts is not None:
            store.history.record_play_event(iid, k, None, ts, source_timezone="UTC")
    return pid


def test_rediscover_ranks_by_aggregate_track_staleness(store):
    iid = store.accounts.upsert_account("main", None, True)
    day = 86400.0
    now = 300 * day
    # Every track played at the same time -> the playlist's median recency is exactly that time.
    _seed_pl(store, iid, "PA", "Ancient", 8, now, play_each_at=[now - 200 * day] * 8)
    _seed_pl(store, iid, "PB", "Dusty", 8, now, play_each_at=[now - 150 * day] * 8)
    _seed_pl(store, iid, "PC", "Fresh", 8, now, play_each_at=[now - 3 * day] * 8)
    _seed_pl(store, iid, "LM", "Liked Music", 8, now, play_each_at=[now - 400 * day] * 8)  # system -> skip
    store.playlists.upsert_playlist(iid, "PE", "Empty", 0, "h_pe", now)                               # empty -> skip
    _seed_pl(store, iid, "PG", "Gen", 8, now, play_each_at=[now - 500 * day] * 8, group="Generated")  # skip

    out = surfaces.rediscover_playlists(store, now, count=2, per=5)
    assert [p["title"] for p in out] == ["Ancient", "Dusty"]   # coldest median first; others excluded
    assert len(out[0]["tracks"]) == 5                          # a teaser, not the full 8
    assert out[0]["track_count"] == 8 and out[0]["last_played"]


def test_rediscover_one_fresh_track_does_not_unstale_a_cold_playlist(store):
    # The reported bug: a playlist with a single recently-played track was ranked as "played hours
    # ago". With median-of-tracks it stays cold, because most of it is cold.
    iid = store.accounts.upsert_account("main", None, True)
    day = 86400.0
    now = 300 * day + day / 2
    # "Decoy": 7 cold tracks (180d) + 1 fresh (1d). MAX would say ~1 day; median says ~180 days.
    _seed_pl(store, iid, "PD", "Decoy", 8, now, play_each_at=[now - 1 * day] + [now - 180 * day] * 7)
    _seed_pl(store, iid, "PW", "Warm", 8, now, play_each_at=[now - 20 * day] * 8)

    out = surfaces.rediscover_playlists(store, now, count=2, per=5)
    assert out[0]["title"] == "Decoy"                          # cold-in-aggregate leads, not the fresh track
    # the displayed time reflects the median (~180d), not the single fresh track (~1d)
    assert "180 days ago" in out[0]["last_played"]


def test_rediscover_treats_never_played_as_coldest(store):
    iid = store.accounts.upsert_account("main", None, True)
    day = 86400.0
    now = 100 * day
    _seed_pl(store, iid, "PP", "Played", 3, now, play_each_at=[now - 10 * day] * 3)
    _seed_pl(store, iid, "PN", "Untouched", 3, now)            # never played -> coldest of all

    out = surfaces.rediscover_playlists(store, now, count=2, per=5)
    assert [p["title"] for p in out] == ["Untouched", "Played"]   # never-played is coldest -> leads
    never = next(p for p in out if p["title"] == "Untouched")
    assert never["last_played"] is None                           # -> "mostly never played" in the UI


def test_rediscover_rotates_through_cold_pool_by_epoch(store):
    # Same erosion/rotation as other Home cards: page through the ranked-by-coldness pool, one page
    # per epoch, wrapping, so you cycle through cold playlists instead of always seeing the same two.
    iid = store.accounts.upsert_account("main", None, True)
    day = 86400.0
    now = 400 * day
    for ytm, title, age in [("PA", "A", 200), ("PB", "B", 150), ("PC", "C", 100), ("PD", "D", 50)]:
        _seed_pl(store, iid, ytm, title, 4, now, play_each_at=[now - age * day] * 4)
    titles = lambda e: [p["title"] for p in surfaces.rediscover_playlists(store, now, count=2, epoch=e)]
    assert titles(0) == ["A", "B"]        # coldest page leads
    assert titles(1) == ["C", "D"]        # next epoch advances to the next-coldest page
    assert titles(2) == ["A", "B"]        # wraps back around the ranked pool


def test_rediscover_rotation_stays_within_coldest_pool(store):
    # The rotating pool is capped to the coldest N: warmer playlists never surface, even across epochs.
    iid = store.accounts.upsert_account("main", None, True)
    day = 86400.0
    now = 400 * day
    for ytm, title, age in [("PA", "A", 300), ("PB", "B", 250), ("PC", "C", 200),
                            ("PD", "D", 150), ("PE", "E", 100), ("PF", "F", 50)]:
        _seed_pl(store, iid, ytm, title, 4, now, play_each_at=[now - age * day] * 4)
    seen = set()
    for e in range(6):
        seen.update(p["title"] for p in surfaces.rediscover_playlists(store, now, count=2, epoch=e, pool=4))
    assert seen == {"A", "B", "C", "D"}   # coldest 4 cycle through; warmest E, F never appear


def _seed_album(store, iid, browse, title, now, played_at=None, n=2, year="2020", thumb="t.jpg"):
    """A saved album of `n` tracks, optionally with timestamped listening events."""
    from yt_playlist.util.matching import identity_key
    store.collection.add_saved_album({"browse": browse, "title": title, "artist": f"{browse} artist",
                                      "year": year, "type": "Album", "thumbnail": thumb})
    keys = []
    for i in range(n):
        t, a = f"{browse} song {i}", f"{browse} artist"
        store.tracks.upsert_track(f"v_{browse}_{i}", t, a, None, None, album_browse_id=browse)
        keys.append(identity_key(t, a))
    if played_at is not None:
        store.history.import_listening_events(iid, [(key, None, played_at) for key in keys],
                                             source_timezone="UTC")


def test_rediscover_albums_empty_when_no_saved(store):
    assert surfaces.rediscover_albums(store, 100.0) == []


def test_rediscover_albums_coldest_first_and_carries_thumbnail(store):
    iid = store.accounts.upsert_account("main", None, True)
    day = 86400.0
    now = 200 * day
    _seed_album(store, iid, "AOLD", "Ancient", now, played_at=now - 150 * day)
    _seed_album(store, iid, "AMID", "Dusty", now, played_at=now - 80 * day)
    _seed_album(store, iid, "AHOT", "Fresh", now, played_at=now - 2 * day)
    _seed_album(store, iid, "ANEW", "Untouched", now)

    out = surfaces.rediscover_albums(store, now, count=3, epoch=0)
    assert [a["title"] for a in out] == ["Ancient", "Dusty"]
    assert out[0]["browse_id"] == "AOLD" and out[0]["thumbnail"] == "t.jpg"
    assert out[0]["artist"] == "AOLD artist" and out[0]["year"] == "2020"


def test_rediscover_albums_rotates_through_cold_pool_by_epoch(store):
    iid = store.accounts.upsert_account("main", None, True)
    day = 86400.0
    now = 400 * day
    for browse, title, age in [("A1", "A", 200), ("A2", "B", 150), ("A3", "C", 100),
                               ("A4", "D", 50), ("A5", "E", 40), ("A6", "F", 35)]:
        _seed_album(store, iid, browse, title, now, played_at=now - age * day)
    titles = lambda e: [a["title"] for a in surfaces.rediscover_albums(store, now, count=3, epoch=e)]
    assert titles(0) == ["A", "B", "C"]      # coldest page leads
    assert titles(1) == ["D", "E", "F"]      # next epoch advances to the next-coldest page
    assert titles(2) == ["A", "B", "C"]      # wraps back around the ranked pool


def test_graduation_ignores_removed_pause_setting(store):
    store.accounts.upsert_account("main", None, True)
    # Existing installations may still have the retired switch saved as disabled.
    store.settings.set_setting("rec_param:graduation_enabled", "0")
    for _ in range(10):
        graduation.graduate_facet(store, "genre:rock", 1.0, now=1000.0, source=1.0)
    assert store.rec_model.get_weights(now=1000.0).get("genre:rock", 1.0) > 1.0


def test_repeated_evidence_graduates(store):
    store.accounts.upsert_account("main", None, True)
    for _ in range(10):
        graduation.graduate_facet(store, "genre:rock", 1.0, now=1000.0, source=1.0)
    # #85 read at the same `now` as the nudges, else read-time reversion (vs real wall-clock time)
    # would erase it before the assertion runs.
    assert store.rec_model.get_weights(now=1000.0).get("genre:rock", 1.0) > 1.0


def test_generators_exclude_dj_mixes(store):
    """#44: a DJ mix / concert (> default maximum track length of 20 min) must not surface in generated-
    playlist candidate pools, even when well-played. Short songs still come through; NULL-duration
    tracks (the common case) are kept."""
    iid = store.accounts.upsert_account("main", None, True)
    now = 1000.0 * 86400
    day = 86400
    store.tracks.upsert_track("v1", "Short Song", "X", None, 200)        # 200s real song
    store.tracks.upsert_track("v2", "Live Set", "X", None, 3600)         # 60-min concert/mix
    store.tracks.upsert_track("v3", "Untimed", "X", None, None)          # unknown duration -> kept
    for d in range(6):                                            # all well-played, then gone quiet
        store.history.record_history_plays(iid, now - (40 + d) * day,
            ["short song|x", "live set|x", "untimed|x"], source_timezone="UTC")

    keys = {r["key"] for r in store.rec_candidates.comfort_candidates(now=now, min_plays=4, recency_full_days=30, limit=20)}
    assert "short song|x" in keys
    assert "untimed|x" in keys
    assert "live set|x" not in keys              # the 60-min mix is excluded from generated playlists


def test_library_candidate_pools_follow_the_saved_duration_limit(store):
    iid = store.accounts.upsert_account("main", None, True)
    titles = [("short", 200), ("boundary", 300), ("long", 301), ("unknown", None)]
    tids = [store.tracks.upsert_track(title, title, "Artist", None, duration) for title, duration in titles]
    pid = store.playlists.upsert_playlist(iid, "PL", "Songs", 4, "h", 1)
    store.playlists.set_playlist_tracks(pid, tids)
    now = 1000 * 86400
    for day in range(4):
        store.history.record_history_plays(iid, now - (40 + day) * 86400,
            [title + "|artist" for title, _ in titles], source_timezone="UTC")
    assert len(store.rec_query.library_songs()) == 4
    rec_params.set_param(store, "max_track_minutes", 5)
    expected = {"short|artist", "boundary|artist", "unknown|artist"}
    assert {t["key"] for t in store.rec_query.library_songs()} == expected
    assert {t["key"] for t in store.rec_candidates.comfort_candidates(now)} == expected
    assert {key for basket in store.rec_evidence.rec_baskets() for key in basket} == expected
    rec_params.reset_param(store, "max_track_minutes")
    assert len(store.rec_query.library_songs()) == 4
    assert len(store.rec_candidates.comfort_candidates(now)) == 4
