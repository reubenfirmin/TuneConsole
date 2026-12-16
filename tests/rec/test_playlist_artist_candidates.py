"""Completion shares canonical artist scores and credits across ranking and expansion."""
import pytest

from yt_playlist.rec import artist_model, surfaces
from yt_playlist.repos import track_sources


def test_completion_ranks_once_without_public_names_or_repeated_credit_reads(store, monkeypatch):
    iid = store.accounts.upsert_account("main", None, True)
    entries = []
    for video, title, name, provider in [
        ("seed", "Anchor", "Seed", "seed"),
        ("one", "First", "Twins", "one"),
        ("two", "Second", "Twins", "two"),
    ]:
        tid = store.tracks.upsert_track(video, title, name, None, 200,
                                       credits=[{"name": name, "id": provider}])
        store.tracks.set_track_genre(tid, "Techno")
        entries.append(tid)
    library = store.playlists.upsert_playlist(iid, "LIB", "Library", 3, "", 1)
    store.playlists.set_playlist_tracks(library, entries)
    target = store.playlists.upsert_playlist(iid, "TARGET", "Target", 1, "", 1)
    store.playlists.set_playlist_tracks(target, entries[:1])
    artists = [store.artists.key(store.artists.track_credits(tid)[0]["artist_id"]) for tid in entries]
    assert artists[1] != artists[2]
    ranks, reads = [], []
    track_keys = type(store.artists).track_keys

    def rank(seeds, *args, **kwargs):
        ranks.append(seeds)
        return [artist_model.ArtistNeighbor(key, score, {}, None)
                for key, score in zip(artists[1:], [0.8, 0.6])]

    def credits(repo, **kwargs):
        reads.append(kwargs)
        return track_keys(repo, **kwargs)

    def public(*args, **kwargs):
        raise AssertionError("Internal completion must retain canonical artist keys")

    monkeypatch.setattr(artist_model, "rank_neighbors", rank)
    monkeypatch.setattr(type(store.artists), "track_keys", credits)
    monkeypatch.setattr(type(store.artists), "public_keys", public)
    suggestions = surfaces.complete_playlist(store, target, limit=4, now=1)
    assert [item.video_id for item in suggestions] == ["one", "two"]
    assert [item.score for item in suggestions] == [0.8, 0.6]
    assert ranks == [{artists[0]}] and reads == [{'keys': {'anchor|seed'}}]


def test_shared_artist_scores_expand_owned_and_discovered_tracks_without_reranking(store, monkeypatch):
    iid = store.accounts.upsert_account("main", None, True)
    tid = store.tracks.upsert_track("owned", "Owned song", "Related", None, 200)
    library = store.playlists.upsert_playlist(iid, "LIB", "Library", 1, "", 1)
    store.playlists.set_playlist_tracks(library, [tid])
    store.discovery.upsert_discovered_track("new song|related", "new", "New song", "Related", "",
                                            None, "Techno", None, "src", 1)
    scores = {store.artists.key("Related"): 0.7}
    refs = store.artists.track_keys()

    def unexpected(*args, **kwargs):
        raise AssertionError("The caller already supplied artist scores and credits")

    monkeypatch.setattr(artist_model, "related_artist_scores", unexpected)
    monkeypatch.setattr(type(store.artists), "track_keys", unexpected)
    candidates = artist_model.artist_track_candidates(store, [], scores=scores, artist_refs=refs)
    assert {row["video_id"] for row in candidates} == {"owned", "new"}
    assert all(row["artist_score"] == 0.7 for row in candidates)
    owned = artist_model.artist_track_candidates(
        store, [], scores=scores, artist_refs=refs, include_out_of_corpus=False)
    assert [row["video_id"] for row in owned] == ["owned"]


@pytest.mark.parametrize('file_positions', [(), (0, 1, 2, 3), (1, 2)])
def test_completion_uses_the_same_artist_and_genre_rules_for_every_storage_type(
        store, tmp_path, monkeypatch, file_positions):
    """Storage cannot add candidates, bypass genre rules, or change their ranking."""
    account = store.accounts.upsert_account('main', None, True)
    entries = []
    for video, title, artist, genre in [
        ('seed', 'Anchor', 'Seed', 'Techno'),
        ('same', 'Another from Seed', 'Seed', 'Techno'),
        ('related', 'Related song', 'Related', 'Techno'),
        ('outside', 'Different genre', 'Related', 'Classical'),
    ]:
        entry = store.tracks.upsert_track(video, title, artist, 'Album', 200)
        store.tracks.set_track_genre(entry, genre)
        entries.append(entry)
    library = store.playlists.upsert_playlist(account, 'LIB', 'Library', len(entries), '', 1)
    store.playlists.set_playlist_tracks(library, entries)
    target = store.playlists.upsert_playlist(account, 'TARGET', 'Target', 1, '', 1)
    store.playlists.set_playlist_tracks(target, entries[:1])
    expected = [store.tracks.catalog_subject(entry)['identity_key'] for entry in entries[1:3]]
    related = store.artists.key('Related')
    monkeypatch.setattr(artist_model, 'rank_neighbors', lambda *a, **k: [
        artist_model.ArtistNeighbor(related, 0.8, {}, None)])
    before = surfaces.complete_playlist(store, target, limit=4, now=1)
    assert [item.key for item in before] == expected

    # Keep recording IDs, credits, membership and metadata fixed. Make files
    # the only available sources for these recordings, including a seed when
    # testing a local-only playlist.
    with store.conn:
        for index in file_positions:
            original = store.conn.execute('SELECT * FROM track_sources WHERE id=?', (entries[index],)).fetchone()
            entry = track_sources.create(store.conn, original['recording_id'], None, None,
                original['title'], original['artist'], local={
                    'local_id': f'file-{index}', 'local_root': str(tmp_path),
                    'local_path': str(tmp_path / f'{index}.flac'),
                    'local_file': {'revision': [1, 2, 3, 4], 'details': {}}, 'local_present': 1})
            store.conn.execute('UPDATE track_sources SET available=1, effective_available=1 WHERE id=?', (entry,))
            store.conn.execute('UPDATE track_sources SET available=0, effective_available=0 WHERE id=?',
                               (entries[index],))
            store.conn.execute('''INSERT INTO entry_artists(entry_id,position,artist_id,credit,source)
                SELECT ?,position,artist_id,credit,source FROM entry_artists WHERE entry_id=?''',
                (entry, entries[index]))
    after = surfaces.complete_playlist(store, target, limit=4, now=1)
    assert [(item.key, item.score, item.reason) for item in after] == [
        (item.key, item.score, item.reason) for item in before]
    assert [item.local_id for item in after] == [
        f'file-{index}' if index in file_positions else None for index in (1, 2)]
    assert [item.video_id for item in after] == [
        None if index in file_positions else video for index, video in ((1, 'same'), (2, 'related'))]
