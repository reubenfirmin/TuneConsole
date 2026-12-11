"""Playlist edits refine later grooming without discarding a completed pass."""
from collections import defaultdict

import pytest

from tests.enrichment_support import complete_entries
from tests.store_fixture_support import file_consumer_store
from tests.test_music_api import song
from yt_playlist.rec import group_graph, group_similarity, live_group_worker
from yt_playlist.repos import group_neighbor_inputs, live_group_queries


@pytest.mark.parametrize('change', ('mirror', 'members', 'scope'))
@pytest.mark.parametrize('operation', ('groom', 'seed', 'initial'))
def test_playlist_changes_publish_and_next_pass_uses_current_evidence(
        file_consumer_store, monkeypatch, change, operation):
    store = file_consumer_store
    songs = [song(store, f'playlist-publication-{number}') for number in range(3)]
    complete_entries(store, [source for _recording, source in songs], now=1.)
    account = store.accounts.upsert_account('main', None, True)
    # Isolate this relationship from the fixture's general Library playlist.
    general = store.conn.execute("SELECT id FROM active_playlists WHERE provider_playlist_id='PLlibrary'").fetchone()[0]
    store.playlists.set_playlist_tracks(general, [])
    playlist = store.playlists.upsert_playlist(account, 'PLevidence', 'Shared interest', 2, 'first', 1.)
    store.playlists.set_playlist_tracks(playlist, [source for _recording, source in songs[:2]])
    captured = []

    def evidence(reader):
        library = group_neighbor_inputs.library_identity_artists(reader.conn)
        memberships = defaultdict(set)
        for playlist_id, key in reader.rec_evidence.repository.playlist_memberships(
                excluded=reader.rec_evidence._excluded_playlists()):
            memberships[key].add(playlist_id)
        # Controlled sound measurements; actual playlist reads, fingerprints,
        # scoring, writes and snapshot publication guards remain in use.
        dimensions = len(group_similarity.DIMENSIONS)
        rows = [group_similarity.likeness_recording(
            group_similarity.Recording(key, 'house', 'electronic', None,
                (.5,) + (0,) * (dimensions - 1), (1,) + (0,) * (dimensions - 1), 'test'),
            artist=recording, playlists=memberships[key])
            for key, (recording, _artist) in library.items()]
        captured.append((rows, library))
        return rows, library

    monkeypatch.setattr(group_graph, '_evidence', evidence)
    changed = False

    def edit():
        nonlocal changed
        if changed:
            return
        changed = True
        if change == 'mirror':
            state = store.playlists.repository.mirror_state(playlist)
            assert store.playlists.repository.confirm_mirror(playlist, {
                'local_revision': state['local_revision'], 'confirmed_at': 2.,
                'title': state['title'], 'items': []})
        elif change == 'members':
            store.playlists.set_playlist_tracks(playlist, [songs[0][1]])
        else:
            store.playlists.set_playlist_provenance(
                'PLevidence', origin='tuneconsole', adopted=False, account_id=account)

    if operation == 'groom':
        original = live_group_worker._revisions

        def revisions(*args, **kwargs):
            result = original(*args, **kwargs)
            edit()
            return result

        monkeypatch.setattr(live_group_worker, '_revisions', revisions)
        assert live_group_worker._groom_batch(store, 700.)
    elif operation == 'seed':
        original = live_group_worker.live_group_seed.plan

        def plan(*args, **kwargs):
            result = original(*args, **kwargs)
            edit()
            return result

        monkeypatch.setattr(live_group_worker.live_group_seed, 'plan', plan)
        assert live_group_worker.seed(store, 700.)
    else:
        original = group_graph.group_neighbors.build

        def build(*args, **kwargs):
            result = original(*args, **kwargs)
            edit()
            return result

        monkeypatch.setattr(group_graph.group_neighbors, 'build', build)
        monkeypatch.setattr(group_graph, 'initial_due', lambda _store: True)
        assert group_graph.prepare_initial(store, 700.)

    assert changed
    rows, library = captured[0]
    by_id = {library[row.sound.key][0]: row for row in rows}
    assert playlist in by_id[songs[0][0]].playlists & by_id[songs[1][0]].playlists
    assert 'playlist' in group_similarity.likeness_pair(
        by_id[songs[0][0]], by_id[songs[1][0]]).evidence
    first = group_graph._fingerprints(rows)

    # A subsequent pass re-reads the actual memberships, rather than freezing
    # the first pass's evidence or dropping playlists from the model.
    assert live_group_worker._groom_batch(store, 701.)
    rows, library = captured[-1]
    current = group_graph._fingerprints(rows)
    assert (current == first) is (change == 'mirror')
    states = live_group_queries.member_states(store.conn)
    assert all(states[recording][1] == current[key]
               for key, (recording, _artist) in library.items())
    assert group_graph._cursor(store)['at'] == 701.
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()
