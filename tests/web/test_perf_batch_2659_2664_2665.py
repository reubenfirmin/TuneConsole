"""Regression tests for P1 performance batch (#2659, #2664, #2665)."""
import json
from types import SimpleNamespace

from tests.enrichment_support import seed_enrichment
from tests.web.test_taste_share import profile as _guest_profile_doc
from tests.web_support import _client
from yt_playlist.composition import suggestion_composition, taste_reading_composition
from yt_playlist.core.worker_coordinator import BACKGROUND, WorkerCoordinator
from yt_playlist.library import artist_neighbors, ratings, taste_share
from yt_playlist.rec import group_viz, taste_analysis, vibe_accuracy
from yt_playlist.web.routes import taste_share as taste_share_routes


# ---------------------------------------------------------------------------
# #2659: Playlist detail delegation, revealed suggestions, artist batch & TTL
# ---------------------------------------------------------------------------


def test_playlist_detail_uses_row_delegation_and_revealed_suggestions(store):
    iid = store.accounts.upsert_account('main', None, True)
    pid = store.playlists.upsert_playlist(iid, 'PL1', 'Delegated Mix', 3, 'h', 1.0)
    tids = [store.tracks.upsert_track(f'v{i}', f'Song {i}', 'Artist X', 'Alb', 180, 1) for i in range(3)]
    store.playlists.set_playlist_tracks(pid, tids)
    c = _client(store, lambda: {iid: SimpleNamespace()})

    resp = c.get(f'/playlist/{pid}')
    assert resp.status_code == 200
    html = resp.text
    assert 'id="playlist-track-body" x-ref="body" x-ignore' in html
    assert 'hx-trigger="revealed"' in html
    assert f'data-play-playlist="{pid}"' in html
    assert 'data-like-btn' in html
    assert 'data-playlist-select' in html
    tbody_html = html.split('id="playlist-track-body"', 1)[1].split('</tbody>', 1)[0]
    assert 'x-data=' not in tbody_html


def test_artist_neighbors_ttl_cache_and_batched_get_artists(store, monkeypatch):
    artist_neighbors._CACHE.clear()
    calls = []

    class FakeClient:
        def get_artist(self, browse):
            calls.append(browse)
            return {'related': {'results': [{'browseId': 'UC' + 'a' * 22, 'title': 'Related Artist'}]}}

    now = [1000.0]
    monkeypatch.setattr(artist_neighbors.time, 'monotonic', lambda: now[0])
    client = FakeClient()
    ref = {'provider_ids': {'youtube': 'UC-root'}}
    first = artist_neighbors.youtube(client, ref)
    second = artist_neighbors.youtube(client, ref)
    assert first == second and len(first) == 1
    assert len(calls) == 1

    now[0] += artist_neighbors._CACHE_TTL_SECONDS + 1.0
    artist_neighbors.youtube(client, ref)
    assert len(calls) == 2

    # Separate client instances never share cached entries even after GC.
    other = FakeClient()
    artist_neighbors.youtube(other, ref)
    assert len(calls) == 3

    a1 = store.artists.ensure_artist('Artist Alpha', provider='youtube', provider_id='UC' + 'a' * 22)
    a2 = store.artists.ensure_artist('Artist Beta', provider='youtube', provider_id='UC' + 'b' * 22)
    batched = store.artists.get_artists([a1, a2, a1])
    assert batched[a1]['name'] == 'Artist Alpha'
    assert batched[a2]['name'] == 'Artist Beta'

    monkeypatch.setattr(
        suggestion_composition, '_DEFAULT_GET_ARTIST',
        suggestion_composition._DEFAULT_GET_ARTIST,
    )


# ---------------------------------------------------------------------------
# #2664: Taste caching, deterministic beta band, SQL coverage/histogram, /share
# ---------------------------------------------------------------------------


def test_group_viz_beta_band_deterministic_and_accuracy_stat_cached(tmp_path):
    lo1, hi1 = group_viz._beta_band(3.0, 5.0)
    lo2, hi2 = group_viz._beta_band(3.0, 5.0)
    assert (lo1, hi1) == (lo2, hi2)
    assert 0.0 < lo1 < hi1 < 1.0

    vibe_accuracy._HISTORY_CACHE.clear()
    payload = {'_meta': {'scope': 'vibe'}, 'events': [{'at': 100.0, 'predicted': 1, 'actual': 1}]}

    class FakeFiles:
        def _path(self, name):
            p = tmp_path / f'{name}.json'
            if not p.exists():
                p.write_text(json.dumps(payload), encoding='utf-8')
            return p

        def read(self, name):
            reads.append(name)
            return json.loads((tmp_path / f'{name}.json').read_text(encoding='utf-8'))

    reads = []
    files = FakeFiles()
    assert vibe_accuracy.history(files, 'relax') == vibe_accuracy.history(files, 'relax')
    assert len(reads) == 1


def test_taste_inline_overview_summary_and_pagination(store, monkeypatch):
    breadth_doc = {'families': {'Rock': 1.0}, 'breadth': 0.5, 'n_families': 1, 'n_tagged': 9}
    store.rec_proposals.publish_library_taste_summary({
        'breadth': breadth_doc,
        'eras': [{'decade': '2010s', 'count': 9}],
    }, 1000.0)
    assert taste_analysis.prepared_breadth(store) == breadth_doc
    assert taste_analysis.prepared_eras(store) == [{'decade': '2010s', 'count': 9}]

    # Ban > 50 tracks so feedback panel paginates at 50/page
    main = store.accounts.upsert_account('main', None, True)
    for idx in range(55):
        store.tracks.upsert_track(f'ban-{idx}', f'Banned {idx}', 'Art', '', 120)
        ratings.record_confirmed(store, main, f'ban-{idx}', 'DISLIKE', 1000.0 + idx)
    assert store.rec_model.dislike_count() >= 55
    assert len(store.rec_model.list_dislikes(limit=50, offset=0)) == 50
    assert len(store.rec_model.list_dislikes(limit=50, offset=50)) >= 5

    c = _client(store, lambda: {main: SimpleNamespace()})
    page_resp = c.get('/taste')
    assert page_resp.status_code == 200
    assert 'Loading Overview…' not in page_resp.text
    assert 'hx-get="/taste/panels/overview" hx-trigger="taste-retry"' in page_resp.text
    assert 'hx-get="/taste/panels/feedback" hx-trigger="intersect once, taste-retry"' in page_resp.text

    fb1 = c.get('/taste/panels/feedback')
    fb2 = c.get('/taste/panels/feedback?page=2')
    assert fb1.status_code == 200 and fb2.status_code == 200
    assert '/taste/panels/feedback?page=2' in fb1.text
    assert '/taste/panels/feedback?page=1' in fb2.text

    # confidence_histogram & training_coverage cache cleanly
    assert isinstance(store.vibe_predictions.repository.confidence_histogram(), list)
    assert isinstance(store.vibe_predictions.training_coverage(), list)


def test_taste_share_guest_caches_collections_and_empty_rank():
    doc = _guest_profile_doc()
    guest = taste_share.GuestProfile(doc)
    first_art = taste_share_routes._artwork(guest)
    second_art = taste_share_routes._artwork(guest)
    assert first_art is second_art
    first_colls = taste_share_routes._collections(guest, first_art)
    second_colls = taste_share_routes._collections(guest, first_art)
    assert first_colls is second_colls
    assert len(first_colls) >= 1

    # Empty key set caches _rank_signature
    doc_empty = _guest_profile_doc()
    doc_empty['taste']['suppressed_keys'] = ['one', 'two']
    empty_guest = taste_share.GuestProfile(doc_empty)
    assert empty_guest._ranked_songs() == []
    assert empty_guest._rank_signature is not None
    assert empty_guest._ranked_songs() == []


# ---------------------------------------------------------------------------
# #2665: Action Log pagination, Enrichment caching/lazy load, Cleanup menu
# ---------------------------------------------------------------------------


def test_actions_page_hydrates_only_visible_slice_and_undo_parent(store, monkeypatch):
    iid = store.accounts.upsert_account('main', None, True)
    aid_first = store.actions.record_action(
        'rename_playlist', json.dumps({'playlist': 'A', 'from': 'Old First', 'to': 'New First'}),
        '{}', 'executed', None, 100.0,
    )
    for idx in range(55):
        store.actions.record_action(
            'rename_playlist', json.dumps({'playlist': 'A', 'from': f'O{idx}', 'to': f'N{idx}'}),
            '{}', 'executed', None, 200.0 + idx,
        )
    # Latest action is an UNDO pointing to the first action on page 2
    store.actions.record_action(
        'undo', json.dumps({'undid': aid_first}), '{}', 'executed', None, 500.0,
    )

    c = _client(store, lambda: {iid: SimpleNamespace()})
    page1 = c.get('/actions')
    assert page1.status_code == 200
    assert 'Page 1 of 2' in page1.text
    assert '/actions?page=2' in page1.text
    assert 'renamed “Old First” to “New First”' in page1.text  # resolved parent from page 2
    assert 'N54' in page1.text
    assert 'N0' not in page1.text  # page 2 item omitted from page 1 DOM

    page2 = c.get('/actions?page=2')
    assert page2.status_code == 200
    assert 'Page 2 of 2' in page2.text
    assert 'N0' in page2.text


def test_enrich_lazy_advanced_stats_single_scan_and_run_ids(store, monkeypatch):
    tid = store.tracks.upsert_track('enr-1', 'Enrich Song', 'Artist', '', 200)
    seed_enrichment(store, tid, 'Rock', '1999')
    rid = store.tracks.recording_for_entry(tid)
    with store.conn:
        store.conn.execute(
            'INSERT INTO recording_enrichment_runs(recording_id, run_id, position, completed_at, is_refresh) '
            'VALUES (?, ?, 1, ?, 1)',
            (rid, 'run-1', 1005.0),
        )

    assert store.enrichment_reports.run_ids() == [
        {'id': run['id']} for run in store.enrichment_reports.run_timelines()
    ]
    snap = store.enrichment_reports.stats_snapshot(950.0, 1010.0, active_run_id='run-1')
    assert snap['recent_enriched'] == store.enrichment_reports.recent_enrichment_count(1010.0)
    assert snap['run_coverage'] == store.enrichment_reports.current_run_coverage('run-1')

    c = _client(store, lambda: {})
    page = c.get('/enrich')
    assert page.status_code == 200
    assert 'id="recognized-genre-tags"' not in page.text
    assert 'hx-get="/enrich/advanced/genres"' in page.text

    adv = c.get('/enrich/advanced/genres')
    assert adv.status_code == 200
    assert 'id="recognized-genre-tags"' in adv.text

    opened = c.get('/enrich?advanced=genres')
    assert opened.status_code == 200
    assert 'id="recognized-genre-tags"' in opened.text


def test_cleanup_single_shared_pie_svg(store):
    iid = store.accounts.upsert_account('main', None, True)
    tids = [store.tracks.upsert_track(f'cl-{i}', f'Cleanup {i}', 'Art', '', 180, 1) for i in range(12)]
    p1 = store.playlists.upsert_playlist(iid, 'PL_A', 'Overlap One', 6, 'h1', 1.0)
    p2 = store.playlists.upsert_playlist(iid, 'PL_B', 'Overlap Two', 6, 'h2', 1.0)
    p3 = store.playlists.upsert_playlist(iid, 'PL_C', 'Overlap Three', 6, 'h3', 1.0)
    store.playlists.set_playlist_tracks(p1, tids[:6])
    store.playlists.set_playlist_tracks(p2, tids[2:8])
    store.playlists.set_playlist_tracks(p3, tids[4:10])

    c = _client(store, lambda: {iid: SimpleNamespace()})
    r1 = c.get('/cleanup')
    assert r1.status_code == 200
    assert r1.text.count('class="ov-row"') >= 2
    assert r1.text.count('role="menu" aria-label="Overlap actions"') == 1
    assert 'showMore()' in r1.text


def test_background_worker_reads_succeed_without_writer_connection(store):
    from yt_playlist.controllers.cleanup import prepare_cleanup

    iid = store.accounts.upsert_account('main', None, True)
    tid = store.tracks.upsert_track('bg-1', 'Background Song', 'Artist', '', 180, 1)
    pid = store.playlists.upsert_playlist(iid, 'PL_BG', 'Background Mix', 1, 'h', 1.0)
    store.playlists.set_playlist_tracks(pid, [tid])

    def _run():
        with store.read_view() as reader:
            cov = reader.enrichment_reports.scope_coverage(with_unmodeled_keys=True)
            runs = reader.model_selection.repository.selection_runs(limit=6, offset=0)
            rids = reader.enrichment_reports.run_ids()
            facts = reader.playlists.repository.cleanup_membership_facts('Generated')
            prep = prepare_cleanup(reader)
            return cov['library']['total'], runs, rids, len(facts['playlists']), len(prep.playlists)

    coordinator = WorkerCoordinator(store)
    try:
        total, runs, rids, n_facts, n_prep = coordinator.submit(
            _run, name='test-bg-2664-2665', priority=BACKGROUND,
        ).result(5)
    finally:
        coordinator.shutdown()
        assert coordinator.join(5)
    assert total >= 1 and isinstance(runs, list) and isinstance(rids, list) and n_facts >= 1 and n_prep >= 1
