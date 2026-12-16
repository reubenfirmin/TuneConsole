"""Best-effort evidence does not authorize writes to invalid destinations."""
import pytest

from tests.enrichment_support import complete_entries
from tests.rec.test_live_group_worker import _row
from tests.test_music_api import song
from yt_playlist.rec import group_graph, group_grooming, live_group_worker
from yt_playlist.repos import catalog_keys, live_group_queries


@pytest.mark.parametrize('operation', ('groom', 'seed', 'initial'))
def test_completed_group_work_cannot_write_a_merged_recording(store, monkeypatch, operation):
    recordings = [song(store, f'publication-identity-{number}') for number in range(2)]
    complete_entries(store, [source for _recording, source in recordings], now=1.)
    library = {key: (recording, recording) for recording, key in store.conn.execute(
        'SELECT id,identity_key FROM recordings')}
    evidence = [_row(key, recording) for key, (recording, _artist) in library.items()]
    monkeypatch.setattr(group_graph, '_evidence', lambda _reader: (evidence, library))

    def merge():
        with store.conn:
            catalog_keys.redirect(store.conn, recordings[0][0], recordings[1][0], 'test', '{}')

    if operation == 'groom':
        original = group_grooming.plan_batch

        def revisions(*args, **kwargs):
            result = original(*args, **kwargs)
            merge()
            return result

        monkeypatch.setattr(group_grooming, 'plan_batch', revisions)
        run = live_group_worker._groom_batch
    elif operation == 'seed':
        original = live_group_worker.live_group_seed.plan

        def plan(*args, **kwargs):
            result = original(*args, **kwargs)
            assert result
            merge()
            return result

        monkeypatch.setattr(live_group_worker.live_group_seed, 'plan', plan)
        run = live_group_worker.seed
    else:
        original = group_graph.group_neighbors.build

        def build(*args, **kwargs):
            result = original(*args, **kwargs)
            assert result['edges']
            merge()
            return result

        monkeypatch.setattr(group_graph.group_neighbors, 'build', build)
        run = group_graph.prepare_initial

    with pytest.raises(ValueError, match='deleted or merged'):
        run(store, 700.)
    assert not store.conn.execute('SELECT 1 FROM recording_neighbor_edges').fetchone()
    assert not store.conn.execute('SELECT 1 FROM taste_groups').fetchone()
    assert not store.conn.execute('SELECT 1 FROM group_members WHERE groomed_input_digest IS NOT NULL').fetchone()
    assert group_graph._cursor(store) == {}


def test_completed_grooming_cannot_overwrite_a_changed_membership(store, monkeypatch):
    recording, source = song(store, 'publication-membership')
    complete_entries(store, [source], now=1.)
    key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?', (recording,)).fetchone()[0]
    monkeypatch.setattr(group_graph, '_evidence',
                        lambda _reader: ([_row(key, recording)], {key: (recording, recording)}))
    assert live_group_worker._groom_batch(store, 700.)
    previous = group_graph._cursor(store)
    assert live_group_queries.member_states(store.conn)[recording][0] is not None
    original = group_grooming.plan_batch

    def revisions(*args, **kwargs):
        result = original(*args, **kwargs)
        with store.conn:
            store.conn.execute('UPDATE group_members SET group_id=NULL WHERE recording_id=?', (recording,))
        return result

    monkeypatch.setattr(group_grooming, 'plan_batch', revisions)
    with pytest.raises(ValueError, match='membership changed'):
        live_group_worker._groom_batch(store, 701.)
    assert live_group_queries.member_states(store.conn)[recording][0] is None
    assert group_graph._cursor(store) == previous
