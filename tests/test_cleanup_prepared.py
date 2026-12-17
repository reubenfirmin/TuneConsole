"""Cleanup shares detached inputs, pair work and the page's Home summary."""
from itertools import combinations as original_combinations

from fastapi.testclient import TestClient
import pytest

from yt_playlist.controllers.cleanup import prepare_cleanup
from yt_playlist.library import cleanup_analysis as analysis
from yt_playlist.repos.models import CleanupPreferences, Playlist, PlaylistMemberships
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('size', [12, 48, 120])
def test_categories_and_summary_compare_each_candidate_once(size, monkeypatch):
    playlists = [Playlist(i, 1, f'PL{i}', f'Playlist {i}', 8, '', 1, 1, 1)
                 for i in range(size)]
    keys = {p.id: tuple(str(k) for k in range(p.id % 10, p.id % 10 + 8))
            for p in playlists}
    state = analysis.CleanupAnalysis(PlaylistMemberships(playlists, keys, {}, set()),
                                    CleanupPreferences({}, [], set(), set(), []))
    comparisons = 0
    original = analysis.CleanupAnalysis._candidate_pairs

    def counted(*args):
        nonlocal comparisons
        for pair in original(*args):
            comparisons += 1
            yield pair

    monkeypatch.setattr(analysis.CleanupAnalysis, '_candidate_pairs', counted)
    result = analysis.analyze_cleanup(state)
    payload = result.summary().as_payload()
    expected = sum(bool(set(keys[a.id]) & set(keys[b.id])) for a, b in original_combinations(playlists, 2))
    assert comparisons == expected
    assert analysis.cleanup_summary(result).as_payload() == payload
    assert analysis.analyze_cleanup(state).summary().as_payload() == payload
    assert comparisons == expected


@pytest.mark.parametrize('threshold', [-1, 0, 0.5, 1, 1.1])
@pytest.mark.parametrize('members', [
    [[], [], ['a'], ['b'], ['a', 'c'], ['a', 'c'], ['c', 'd']],
    [[str(k) for k in range(i, i + 20)] for i in range(12)],
])
def test_indexed_relationships_match_all_pairs_including_ties(members, threshold):
    playlists = [Playlist(i, 1, f'P{i}', f'Playlist {i}', len(keys), '', 1, 1, 1)
                 for i, keys in enumerate(members)]
    keys = {i: tuple(values) for i, values in enumerate(members)}
    state = analysis.CleanupAnalysis(PlaylistMemberships(playlists, keys, {}, set()),
                                    CleanupPreferences({}, [], set(), set(), []))
    expected_dupes, expected_overlaps = [], []
    for a, b in original_combinations(playlists, 2):
        ka, kb = ({(key, 0) for key in keys[p.id]} for p in (a, b))
        shared = ka & kb
        similarity = len(shared) / len(ka | kb) if ka | kb else 0.0
        if similarity >= threshold:
            expected_dupes.append((a.id, b.id, similarity, shared, ka - kb, kb - ka))
        elif shared:
            expected_overlaps.append((a.id, b.id, shared))
    expected_dupes.sort(key=lambda pair: -pair[2])
    expected_overlaps.sort(key=lambda pair: -len(pair[2]))
    dupes, overlaps = state.relationships(threshold)
    assert [(f.playlist_a.id, f.playlist_b.id, f.similarity, f.shared, f.only_a, f.only_b)
            for f in dupes] == expected_dupes
    assert [(f.playlist_a.id, f.playlist_b.id, f.shared) for f in overlaps] == expected_overlaps
    for finding in [*dupes, *overlaps]:
        assert finding.keys_a is state.occurrences[finding.playlist_a.id]
        assert finding.keys_b is state.occurrences[finding.playlist_b.id]
        assert finding.shared_count == len(finding.shared)


def test_sparse_disjoint_memberships_have_no_candidate_pairs():
    playlists = [Playlist(i, 1, f'P{i}', f'Playlist {i}', 1, '', 1, 1, 1) for i in range(200)]
    keys = {p.id: (str(p.id),) for p in playlists}
    state = analysis.CleanupAnalysis(PlaylistMemberships(playlists, keys, {}, set()),
                                    CleanupPreferences({}, [], set(), set(), []))
    assert list(state._candidate_pairs(0.5)) == []
    assert state.relationships(0.5) == ([], [])


def test_memberships_preferences_and_video_kinds_share_a_snapshot(file_backed_store, monkeypatch):
    store = file_backed_store
    try:
        iid = store.accounts.upsert_account('main', None, True)
        a = store.playlists.upsert_playlist(iid, 'A', 'A', 1, '', 1)
        b = store.playlists.upsert_playlist(iid, 'B', 'B', 1, '', 1)
        track = store.tracks.upsert_track('v', 'Song', 'Artist', None, 100)
        store.playlists.set_playlist_tracks(a, [track])
        store.playlists.set_playlist_tracks(b, [track])
        # Two videos of one recording give two plays and mixed video kinds.
        other = store.tracks.upsert_track('v-other', 'Song', 'Artist', None, 100)
        with store.conn:
            recording = store.conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (track,)).fetchone()[0]
            store.conn.execute('UPDATE track_sources SET recording_id=? WHERE id=?', (recording, other))
            store.conn.execute("UPDATE track_sources SET video_type='MUSIC_VIDEO_TYPE_ATV' WHERE video_id IN "
                               "(SELECT video_id FROM track_sources WHERE id=?)", (track,))
            store.conn.execute("UPDATE track_sources SET video_type='MUSIC_VIDEO_TYPE_OMV' WHERE video_id IN "
                               "(SELECT video_id FROM track_sources WHERE id=?)", (other,))
            from yt_playlist.repos import source_metadata
            source_metadata.refresh_entries(store.conn, (track, other))
        store.playlists.set_playlist_tracks(a, [track, other])
        original = type(store.overlaps).cleanup_preferences

        def change_after_memberships(repo):
            store.playlists.set_playlist_tracks(b, [])
            store.overlaps.ignore_cleanup('B', 'empty', 2)
            return original(repo)

        with monkeypatch.context() as patch:
            patch.setattr(type(store.overlaps), 'cleanup_preferences', change_after_memberships)
            result = analysis.analyze_cleanup(prepare_cleanup(store))
        assert not result.groups
        pair, = result.overlaps
        assert sorted([pair.count_a, pair.count_b]) == [1, 2]
        assert pair.shared_count == 1
        assert result.analysis.memberships.kinds['A'] == 'mixed'
        assert result.analysis.preferences.ignored == {}
        assert analysis.analyze_cleanup(prepare_cleanup(store)).summary().count == 1  # A is tiny; B dismissed
    finally:
        store.conn.close()


def test_page_and_home_summary_share_one_analysis(store, monkeypatch):
    iid = store.accounts.upsert_account('main', None, True)
    track = store.tracks.upsert_track('v', 'Song', 'Artist', None, 100)
    for i in range(10):
        pid = store.playlists.upsert_playlist(iid, f'P{i}', f'Playlist {i}', 1, '', 1)
        store.playlists.set_playlist_tracks(pid, [track])
    memberships = type(store.playlists).cleanup_memberships
    calls = 0

    def bulk(repo):
        nonlocal calls
        calls += 1
        return memberships(repo)

    def no_individual_reads(*args):
        pytest.fail('Cleanup must reuse bulk membership and video kinds')

    monkeypatch.setattr(type(store.playlists), 'cleanup_memberships', bulk)
    monkeypatch.setattr(type(store.playlists), 'get_playlist_track_keys', no_individual_reads)
    monkeypatch.setattr(type(store.playlists), 'playlist_kind', no_individual_reads)
    app = create_app(store, lambda: {}, now_fn=lambda: 1000)
    with TestClient(app) as client:
        response = client.get('/cleanup')
        assert response.status_code == 200
        assert calls == 1
        app.state.ctx.work.coordinator.submit(lambda: None, name='drain cleanup summary').result()
    assert store.rec_proposals.get_proposals('cleanup')['count'] == 10
