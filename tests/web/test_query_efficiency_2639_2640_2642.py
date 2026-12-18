"""Regression tests for #2639, #2640, and #2642 backend query and scoring efficiency."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from starlette.requests import Request

from yt_playlist.composition import suggestion_composition, taste_reading_composition
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.rec import embedding_vectors, embed, group_viz, rec_params, surfaces
from yt_playlist.repos import live_group_queries, playlist_undo


def _fake_request():
    scope = {'type': 'http', 'method': 'GET', 'path': '/', 'headers': []}
    return Request(scope)


# ---------------------------------------------------------------------------
# #2639: Batch artist credits, undo checks, suggestions, and scoped album reads
# ---------------------------------------------------------------------------


def test_artist_links_preload_eliminates_per_row_queries(store, monkeypatch):
    req = _fake_request()
    tid = store.tracks.upsert_track(
        'vid-p1', 'Track One', 'Artist One', 'Album One', 180, True,
        album_browse_id='OLAK-1', credits=[{'name': 'Artist One', 'id': 'UC-1'}],
    )
    row = store.conn.execute(
        'SELECT ta.artist_id FROM entry_artists ta WHERE ta.entry_id=? LIMIT 1', (tid,),
    ).fetchone()
    aid = row[0]
    alb_id = store.collection.repository.ensure_album_identity('OLAK-1')
    with atomic_write(store):
        store.conn.execute(
            'INSERT OR IGNORE INTO album_artists(album_id, artist_id, position, credit) VALUES (?, ?, 0, ?)',
            (alb_id, aid, 'Artist One'),
        )

    for target, method in (
        (type(store.artists.repository), 'video_credits'),
        (type(store.artists.repository), 'album_credits'),
        (type(store.artists), 'album_credits'),
        (type(store.artists), 'get_artist'),
    ):
        monkeypatch.setattr(target, method, lambda *a, _m=method, **kw: (
            (_ for _ in ()).throw(AssertionError(f'unexpected per-row {_m}'))
        ))

    from yt_playlist.web import artist_links
    artist_links.preload(
        req, store.artists,
        tracks=[{'video_id': 'vid-p1', 'artist': 'Artist One'}],
        albums=[{'browse': 'OLAK-1', 'artist': 'Artist One'}],
        artist_ids=[aid],
    )
    links = artist_links.navigation(store.artists)
    ctx = {'request': req}
    t_links = links(ctx, {'video_id': 'vid-p1', 'artist': 'Artist One'})
    a_links = links(ctx, {'browse': 'OLAK-1', 'artist': 'Artist One'}, album=True)
    d_links = links(ctx, {'artist_id': aid, 'artist': 'Artist One'})
    assert t_links and a_links and d_links


def test_playlist_undo_present_ids_batched_in_get_playlists(store, monkeypatch):
    aid = store.accounts.upsert_account('main', 'Main', is_master=True)
    p1 = store.playlists.upsert_playlist(aid, 'PL-1', 'One', 0, '', 1)
    p2 = store.playlists.upsert_playlist(aid, 'PL-2', 'Two', 0, '', 1)
    with atomic_write(store):
        playlist_undo.save(store.conn, p1, json.dumps({'tracks': []}))

    monkeypatch.setattr(playlist_undo, 'present', lambda *a, **kw: (
        (_ for _ in ()).throw(AssertionError('N+1 playlist_undo.present should not run'))
    ))
    playlists = {p.id: p for p in store.playlists.get_playlists()}
    assert playlists[p1].can_undo is True
    assert playlists[p2].can_undo is False


def test_complete_playlist_stops_at_four_youtube_seeds_without_full_scan(store, monkeypatch):
    aid = store.accounts.upsert_account('main', 'Main', is_master=True)
    entries = []
    seen_artists = []
    for i in range(6):
        tid = store.tracks.upsert_track(
            f'v-{i}', f'Song {i}', f'Artist {i}', None, 180,
            credits=[{'name': f'Artist {i}', 'id': f'UC-{i}'}],
        )
        store.tracks.set_track_genre(tid, 'Rock')
        entries.append(tid)
    pid = store.playlists.upsert_playlist(aid, 'PL-SEED', 'Seeds', len(entries), '', 1)
    store.playlists.set_playlist_tracks(pid, entries)

    orig_get = type(store.artists).get_artist
    monkeypatch.setattr(type(store.artists), 'get_artist', lambda self, val: (
        seen_artists.append(val), orig_get(self, val))[1])
    monkeypatch.setattr(surfaces, 'complete_playlist', lambda *a, **kw: [])
    monkeypatch.setattr(suggestion_composition.artist_neighbors, 'youtube', lambda client, ref: [])

    commands = suggestion_composition.suggestions(store, clients=lambda: {'main': object()})
    commands.completion(pid, 100.0)
    assert len(seen_artists) == 4


def test_collection_batched_queries_and_filtered_album_artist_track_calls(store, monkeypatch):
    b1 = store.collection.repository.ensure_album_identity('OLAK-B1')
    b2 = store.collection.repository.ensure_album_identity('OLAK-B2')
    assert store.collection.canonical_album_ids(['OLAK-B1', 'OLAK-B2', 'OLAK-MISSING']) == {
        'OLAK-B1': b1, 'OLAK-B2': b2, 'OLAK-MISSING': None,
    }
    aid = store.accounts.upsert_account('main', 'Main', is_master=True)
    with atomic_write(store):
        store.collection.repository.save_album_membership(b1, aid)
        store.collection.repository.save_album_membership(b2, aid)
    owners = store.collection.saved_album_owners(browse_ids=['OLAK-B1'])
    assert list(owners) == ['OLAK-B1']

    # Verify AnalyticsQueries.artist passes browse_ids to saved_album_ids & saved_album_owners
    from contextlib import nullcontext
    from yt_playlist.controllers.analytics_queries import AnalyticsQueries
    calls = []
    fake_collection = SimpleNamespace(
        artist_albums=lambda aid_val, w: [{'browse': 'OLAK-B1'}],
        saved_album_ids=lambda *, browse_ids=None: calls.append(('ids', tuple(browse_ids or ()))) or {'OLAK-B1'},
        saved_album_owners=lambda *, browse_ids=None: calls.append(('owners', tuple(browse_ids or ()))) or {},
        canonical_album_ids=lambda ids: {'OLAK-B1': b1},
    )
    fake_artists = SimpleNamespace(get_artist=lambda val: {'id': 1, 'name': 'Art', 'provider_ids': {}})
    fake_reader = lambda: nullcontext(SimpleNamespace(
        charts=SimpleNamespace(artist_songs=lambda *a: []),
        collection=fake_collection,
    ))
    aq = AnalyticsQueries(
        reader=fake_reader, listening=Mock(), artists=fake_artists,
        collection=fake_collection, provider=lambda *a: None,
        capture=lambda *a: None, now=lambda: 100.0, album_links=lambda s, c: (s, c),
    )
    aq.artist('Art', None, 1)
    assert calls == [('ids', ('OLAK-B1',)), ('owners', ('OLAK-B1',))]


# ---------------------------------------------------------------------------
# #2640: Enrichment conflict breakdown cache, stats_snapshot + TTL, batched findings
# ---------------------------------------------------------------------------


def test_conflict_support_breakdown_caches_content_and_stats_snapshot_with_busy_ttl(store, monkeypatch):
    from tests.test_youtube_release_year import VIDEO, RELEASE, known_source, compare_years
    from yt_playlist.controllers.enrichment import EnrichmentCommands

    entry = known_source(store)
    store.tracks.retain_youtube_year(entry, VIDEO, '2001', album_browse_id=RELEASE, now=100)
    compare_years(store, entry, '2000')

    reads = []
    orig_read = store.enrichment_reports.read_document
    monkeypatch.setattr(store.enrichment_reports, 'read_document', lambda *a, **kw: (
        reads.append(a), orig_read(*a, **kw))[1])

    c1 = store.enrichment_reports.conflict_support_breakdown()
    c2 = store.enrichment_reports.conflict_support_breakdown()
    assert c1 == c2 and sum(c1.values()) == 1
    assert len(reads) == 1

    # unresolved_enrichment_conflicts uses batched queries (0 per-row provider_findings calls)
    monkeypatch.setattr(store.enrichment_reports.repository, 'provider_findings', lambda *a, **kw: (
        (_ for _ in ()).throw(AssertionError('per-row provider_findings should not be called'))
    ))
    rows = store.enrichment_reports.unresolved_enrichment_conflicts(20, 0)
    assert len(rows) == 1

    # stats_snapshot & active-worker 5s TTL keep live activity/retry fresh
    snaps = []
    orig_snap = store.enrichment_reports.stats_snapshot
    monkeypatch.setattr(store.enrichment_reports, 'stats_snapshot', lambda since, now, run_id=None: (
        snaps.append((now, run_id)), orig_snap(since, now, active_run_id=run_id))[1])
    worker = SimpleNamespace(busy=True, activity={'provider': 'discogs'})
    enrich = EnrichmentCommands(
        store.enrichment_reports, store.enrichment_queue, store.enrichment_state,
        None, store.tracks, store.settings, worker=worker, now=lambda: 1000.0,
    )
    res1 = enrich.query()
    # Mutate enabled while DB writes occur; 5s TTL still avoids re-scanning while updating live enabled/state
    store.settings.set_setting('enrich_worker_enabled', '0')
    res2 = enrich.query()
    assert len(snaps) == 1
    assert res1['enabled'] is True and res2['enabled'] is False
    worker.busy = False
    enrich.query()
    assert len(snaps) == 2
    worker.busy = True
    enrich.query()
    assert len(snaps) == 3


# ---------------------------------------------------------------------------
# #2642: Taste caches, single grouping summary, filtered mode_layers, batch settings, similar
# ---------------------------------------------------------------------------


def test_taste_viz_mode_layers_filters_member_keys(store, monkeypatch):
    head = {'groups': [{'group_id': 'g1', 'name': 'One', 'size': 10, 'display': True}]}
    reads = []
    monkeypatch.setattr(live_group_queries, 'member_keys', lambda conn, keys=None: (
        reads.append(keys), {'a|b': 'g1'} if keys else {}))

    ml = group_viz.mode_layers(store, 1000.0, head)
    assert reads == []  # Zero plays -> zero member_keys scan, yet permanent preserves size 10
    assert ml['permanent']['n'] == 10


def test_taste_grouping_and_settings_batch_params(store, monkeypatch):
    from yt_playlist.controllers.taste_queries import TasteQueries
    from yt_playlist.composition.taste_composition import taste as compose_taste

    prep_calls = []
    ungrouped_calls = []
    monkeypatch.setattr(group_viz, 'prepared', lambda s: (prep_calls.append(True), None)[1])
    monkeypatch.setattr(live_group_queries, 'ungrouped_count', lambda conn: (ungrouped_calls.append(True), 0)[1])

    _, queries = compose_taste(store)
    queries.grouping()
    assert len(prep_calls) == 1 and len(ungrouped_calls) == 1

    # Settings panel uses batched get_settings and calls groups_published & tuning once
    single_gets = []
    batch_gets = []
    orig_get = store.settings.get_setting
    orig_gets = store.settings.get_settings
    monkeypatch.setattr(store.settings, 'get_setting', lambda k, default=None: (
        single_gets.append(k), orig_get(k, default))[1])
    monkeypatch.setattr(store.settings, 'get_settings', lambda ks: (
        batch_gets.append(tuple(ks)), orig_gets(ks))[1])

    pub_calls = []
    tune_calls = []
    monkeypatch.setattr(queries.readings, 'groups_published', lambda: pub_calls.append(True) or None)
    monkeypatch.setattr(queries, 'tuning', lambda now: tune_calls.append(now) or {})
    queries.panel('settings', 1000.0)
    assert len(pub_calls) == 1 and len(tune_calls) == 1
    assert any(len(batch) > 5 for batch in batch_gets)
    assert not any(k.startswith(rec_params.SETTING_PREFIX) and k != rec_params.SETTING_PREFIX + 'weight_revert_halflife_d'
                   for k in single_gets)


def test_similar_uses_track_keys_for_artists_and_batched_memberships(store, monkeypatch):
    tid1 = store.tracks.upsert_track(
        'v-sim-1', 'Modeled One', 'Art', None, 180, True,
        credits=[{'name': 'Art', 'id': 'UC-ART'}],
    )
    store.tracks.upsert_track(
        'v-sim-2', 'Unmodeled Two', 'Art', None, 180, False,
        credits=[{'name': 'Art', 'id': 'UC-ART'}],
    )
    k1, k2 = store.conn.execute(
        "SELECT identity_key FROM recordings WHERE identity_key LIKE 'modeled%' OR identity_key LIKE 'unmodeled%' ORDER BY identity_key"
    ).fetchall()
    k1, k2 = k1[0], k2[0]
    vec = np.array([[1.0, 0.0]], dtype=np.float32)
    monkeypatch.setattr(embedding_vectors, 'load_vectors', lambda s: ([k1], vec, {k1: 0}))

    full_list_calls = []
    orig_track_keys = type(store.artists).track_keys
    monkeypatch.setattr(type(store.artists), 'track_keys', lambda self, **kw: (
        full_list_calls.append(kw), orig_track_keys(self, **kw))[1])
    res = embed.neighbors_for_unmodeled(store, k2, topn=5)
    assert res and res[0][0] == k1
    # Never called track_keys(keys=list(idx)) when track_keys_for_artists is present!
    assert all(kw.get('keys') == [k2] for kw in full_list_calls)

    # Suggestions.similar calls batched song_library_memberships instead of per-item song_library_membership
    monkeypatch.setattr(store.tracks, 'song_library_membership', lambda v: (
        (_ for _ in ()).throw(AssertionError('N+1 song_library_membership should not run'))
    ))
    monkeypatch.setattr(embed, 'track_neighbors', lambda s, k, topn=12: [(k1, 0.9)])
    commands = suggestion_composition.suggestions(store)
    out = commands.similar('v-sim-2', None, 1000.0)
    assert len(out['items']) == 1 and out['items'][0]['owned'] is True
