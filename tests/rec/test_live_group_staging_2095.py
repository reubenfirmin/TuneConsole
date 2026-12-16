"""Verify #2095 live_group_worker stages and discards group descriptions via coordinator finalize."""
from dataclasses import replace

import pytest

from tests.test_music_api import song
from yt_playlist.core.worker_coordinator import WorkerCoordinator
from yt_playlist.rec import group_similarity, live_group_worker
from yt_playlist.repos import live_group_queries
from yt_playlist.repos.live_group_queries import GROUP_DESCRIPTIONS
from yt_playlist.repos.state_document_files import PREPARATION


def _row(key, artist, genre='house'):
    dimensions = len(group_similarity.DIMENSIONS)
    sound = group_similarity.Recording(
        key,
        genre,
        'electronic',
        None,
        (0.5,) + (0.0,) * (dimensions - 1),
        (1.0,) + (0.0,) * (dimensions - 1),
        'v1',
    )
    return group_similarity.likeness_recording(sound, artist=artist)


def test_live_group_groom_stages_and_discards_descriptions_under_coordinator(
        file_backed_store, monkeypatch):
    store = file_backed_store
    rid_a, _ = song(store, 'group-stage-a', title='Sunrise')
    rid_b, _ = song(store, 'group-stage-b', title='Midnight')
    rows = store.conn.execute('SELECT id, identity_key FROM recordings WHERE id IN (?,?)', (rid_a, rid_b)).fetchall()
    key_by_id = {row['id']: row['identity_key'] for row in rows}
    key_a, key_b = key_by_id[rid_a], key_by_id[rid_b]
    evidence = [_row(key_a, 1), _row(key_b, 2)]
    library = {key_a: (rid_a, 1), key_b: (rid_b, 2)}

    monkeypatch.setattr(live_group_worker.group_graph, 'groom_due', lambda *_args: True)
    monkeypatch.setattr(live_group_worker.group_graph, '_evidence', lambda _reader: (evidence, library))

    coordinator = WorkerCoordinator(store)
    try:
        # Seed initial group under the coordinator writer.
        assert coordinator.submit(lambda: live_group_worker.seed(store, 100.0)).result(15) is True
        groups = live_group_queries.definitions(store.conn)
        assert len(groups) == 1
        gid = groups[0]['id']

        # Case 1: Successful grooming turn with updated description stages + commits via finalize (no readonly error).
        updated_desc = {
            gid: {
                **groups[0],
                'name': 'Late Electronic',
                'subtitle': 'Deep synths · Nocturnal',
                'base': 'Electronic',
                'genres': ['House'],
            }
        }
        monkeypatch.setattr(live_group_worker.group_names, 'refreshed_live', lambda *_a, **_kw: updated_desc)
        assert coordinator.submit(lambda: live_group_worker.groom_batch(store, 200.0)).result(15) is True

        refreshed = live_group_queries.definitions(store.conn)
        assert refreshed[0]['name'] == 'Late Electronic'
        assert refreshed[0]['subtitle'] == 'Deep synths · Nocturnal'
        saved_doc = PREPARATION.read(store.conn, GROUP_DESCRIPTIONS)
        assert saved_doc[refreshed[0]['group_id']]['subtitle'] == 'Deep synths · Nocturnal'
        assert store.conn.execute(
            "SELECT COUNT(*) FROM collection_file_writes WHERE owner_id=? AND file_status='pending'",
            (GROUP_DESCRIPTIONS,),
        ).fetchone()[0] == 0

        # Case 2: Failed publication discards reserved group_descriptions receipt cleanly via finalize.
        evidence[0] = replace(
            evidence[0],
            sound=replace(evidence[0].sound, values=(0.8,) + evidence[0].sound.values[1:]),
        )
        failed_desc = {
            gid: {
                **refreshed[0],
                'name': 'Rolled Back Name',
                'subtitle': 'Should be discarded',
                'base': 'Electronic',
            }
        }
        monkeypatch.setattr(live_group_worker.group_names, 'refreshed_live', lambda *_a, **_kw: failed_desc)
        monkeypatch.setattr(
            live_group_queries,
            'advance',
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError('publish aborted')),
        )
        with pytest.raises(RuntimeError, match='publish aborted'):
            coordinator.submit(lambda: live_group_worker.groom_batch(store, 300.0)).result(15)

        assert store.conn.execute(
            "SELECT COUNT(*) FROM collection_file_writes WHERE owner_id=? AND file_status='pending'",
            (GROUP_DESCRIPTIONS,),
        ).fetchone()[0] == 0
        after_fail = live_group_queries.definitions(store.conn)
        assert after_fail[0]['name'] == 'Late Electronic'
        assert after_fail[0]['subtitle'] == 'Deep synths · Nocturnal'
    finally:
        coordinator.shutdown()
        assert coordinator.join(5)
