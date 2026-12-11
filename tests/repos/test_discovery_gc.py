"""Task 2 (#52): TTL-since-first-shown GC of the discovery pool, with held tracks (live generated
playlists) kept, and the acquisition prune respecting the same hold."""
from tests.recommendation_support import publish_bundles

import pytest


def test_gc_expires_aged_presented_tracks_and_keeps_unshown_recent_and_held(store):
    s = store
    day = 86400.0
    for k in ("old|x", "new|y", "held|z", "unshown|w"):
        s.discovery.upsert_discovered_track(k, "v:" + k, k[0], k[0], None, None, None, None, "r", 0.0)
    now = 100 * day
    s.discovery.mark_offered("track", ["old|x", "held|z"], now - 40 * day)   # first_shown 40d ago -> aged
    s.discovery.mark_offered("track", ["new|y"], now - 5 * day)              # first_shown 5d ago -> fresh
    s.discovery.upsert_discovered_track("recent|r", "v2", "Recent", "R", None, None, None, None,
                              "radio:seed", now - 5 * day)
    out = s.discovery.gc_discovery_pool(now, gc_days=30, held_track_keys={"held|z"})
    keys = {r["identity_key"] for r in s.discovery.get_discovered_tracks()}
    assert keys == {"new|y", "held|z", "recent|r", "unshown|w"}
    assert out["tracks"] == 1


@pytest.mark.parametrize('kind', ['track', 'album', 'artist'])
def test_expiry_waits_for_initial_presentation_and_later_views_do_not_extend_it(store, kind):
    day = 86400
    if kind == 'track':
        identifier = store.discovery.upsert_discovered_track(
            'song|artist', 'video', 'Song', 'Artist', None, None, None, None, 'radio:seed', 0)
        view = store.discovery.discovery_track_view
    elif kind == 'album':
        identifier = 'release'
        store.discovery.upsert_discovered_album(identifier, 'Artist', 'Album', None, None, 0)
        view = store.discovery.discovery_album_view
    else:
        identifier = 'Artist'
        store.discovery.upsert_discovered_artist(identifier, .5, None, None, None, 0)
        view = store.discovery.discovery_artist_view

    # Even a long-unseen candidate waits for its first actual presentation.
    assert store.discovery.gc_discovery_pool(100 * day, 30, set())[kind + 's'] == 0
    assert view(100 * day, 30)[0]['gc_at'] is None
    store.discovery.mark_offered(kind, [identifier], 100 * day)
    assert view(100 * day, 30)[0]['gc_at'] == 130 * day

    store.discovery.mark_offered(kind, [identifier], 129 * day)
    assert view(129 * day, 30)[0]['gc_at'] == 130 * day
    assert store.discovery.gc_discovery_pool(130 * day - 1, 30, set())[kind + 's'] == 0
    assert store.discovery.gc_discovery_pool(130 * day, 30, set())[kind + 's'] == 1
    assert view(130 * day, 30) == []


def test_gc_albums_and_artists_by_clock(store):
    s = store
    day = 86400.0
    s.discovery.upsert_discovered_album("b1", "A", "Alb", "2020", None, 0.0, genre=None)
    s.discovery.upsert_discovered_artist("Art", 0.5, None, None, None, 0.0, genre=None)
    now = 100 * day
    s.discovery.mark_offered("album", ["b1"], now - 40 * day)
    s.discovery.mark_offered("artist", ["Art"], now - 40 * day)
    out = s.discovery.gc_discovery_pool(now, gc_days=30, held_track_keys=set())
    assert out["albums"] == 1 and out["artists"] == 1
    assert s.discovery.get_discovered_albums() == [] and s.discovery.get_discovered_artists() == []


def test_prune_keeps_held_generated_keys(store):
    s = store
    s.discovery.upsert_discovered_track("g|x", "v", "A", "X", None, None, None, None, "r", 0.0)
    s.discovery.prune_discovered_tracks({"g|x"}, held_keys={"g|x"})         # in library but held -> kept
    assert {r["identity_key"] for r in s.discovery.get_discovered_tracks()} == {"g|x"}
    s.discovery.prune_discovered_tracks({"g|x"})                            # no hold -> pruned
    assert s.discovery.get_discovered_tracks() == []


def test_gc_removes_stale_tracks_from_cached_fresh_and_mode_recommendations(store):
    s = store
    for key, found in (("old", 0), ("held", 0), ("recent", 99 * 86400)):
        s.discovery.upsert_discovered_track(key, "v:" + key, key, "Artist", None, None, "House", "2020", "album", found)
        s.discovery.mark_offered('track', [key], found)
    items = [{"key": key, "title": key,'artist':'Artist'} for key in ("old", "held", "recent")]
    publish_bundles(s,{'all':{'fresh':items},'123':{'fresh':items}},1,fresh=items)
    s.enrichment_state.record_enrichment_attempt("old", "musicbrainz", {}, now=1)
    s.discovery.gc_discovery_pool(100 * 86400, 30, {"held"})
    for surface,mode in (('fresh','all'),('home','all'),('home','123')):
        assert {t['key'] for t in s.recommendations.candidate_page(surface,mode,'fresh')['tracks']}=={'held','recent'}


def test_orphan_cleanup_preserves_tracks_in_generated_playlists(store):
    s = store
    s.discovery.upsert_discovered_album('gone-album','Artist','Gone',None,None,0)
    for key in ("held", "unheld"):
        s.discovery.upsert_discovered_track(key, "v:" + key, key, "Artist", None, None, None, None, "gone-album", 0)
    s.discovery.delete_discovered_albums(['gone-album'])
    assert s.discovery.prune_orphan_discovered_tracks(held_keys={"held"}) == 1
    assert set(s.discovery.discovered_tracks_by_keys(["held", "unheld"])) == {"held"}
