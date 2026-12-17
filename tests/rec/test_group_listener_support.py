"""A change in the listener and a change in the musical partition are independent."""
import pytest

from tests.group_support import publish_keyed
from tests.rec.test_permanent_taste import DAY, _complete, _track
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE
from yt_playlist.core.worker_coordinator import WorkerCoordinator
from yt_playlist.library import mix_listening
from yt_playlist.rec import (group_graph, group_grooming, group_learning, group_neighbors,
                             group_viz, listener_affinity, live_group_seed, live_group_worker,
                             permanent_taste, rec_params)
from yt_playlist.repos import live_group_queries


START = 100 * DAY + 43200


def _grouped_songs(store):
    account = store.accounts.upsert_account('listener', None, True)
    keys = [_track(store, f'v{i}', f'Song {i}', f'Artist {i}', 'Jazz' if i < 4 else 'House')
            for i in range(8)]
    pending = store.prepared_content.pending()
    store.prepared_content.publish_capture(store.prepared_content.capture(pending), START)
    groups = publish_keyed(store, [('Jazz', keys[:4], .1), ('House', keys[4:], .9)])
    assert groups[keys[0]] != groups[keys[-1]]
    return account, keys, groups


def test_personal_responses_leave_likeness_and_placement_unchanged(file_backed_store):
    store = file_backed_store
    account, keys, groups = _grouped_songs(store)
    assert group_graph.prepare_initial(store, START)

    def musical_inputs():
        with store.read_snapshot() as snapshot:
            evidence, _ = group_graph._evidence(snapshot.store)
            membership = live_group_queries.member_keys(snapshot.store.conn)
            graph = group_neighbors.build(evidence, membership)
            assert graph['edges'] and set(graph['keys']) == set(keys)
            placement = live_group_seed.plan(evidence)
            assert placement
            crossings = live_group_queries.adjacency_map(snapshot.store.conn)
            assert crossings
            return group_graph._fingerprints(evidence), graph, placement, membership, crossings

    before = musical_inputs()
    assert not listener_affinity.for_listener(store, account, START)['recording']
    head = group_viz.prepared(store)
    assert group_learning.mix_allocation(store, head, START) == dict.fromkeys(groups.values(), .5)
    store.tracks.record_item_ratings(account, {'v0': 'LIKE'}, source='api', now=START)
    store.rec_model.record_feedback('home', keys[1], 'more', now=START + 1)
    for day in range(6):
        store.history.record_play_event(account, keys[0], 'v0', START + day * DAY, source_timezone='UTC')
    now = START + 7 * DAY
    _complete(store, now)
    mix_listening.prepare(store, now)
    scores = listener_affinity.for_listener(store, account, now)['recording']
    assert scores[keys[0]]['score'] > 0 and keys[-1] not in scores
    assert group_learning.mix_allocation(store, head, now)[groups[keys[0]]] > .5
    assert musical_inputs() == before


def _regroup(store, monkeypatch, now, keys, destination=None):
    """Control only the musical decision. Exercise the actual transaction and handoff."""
    ids = live_group_queries.membership_ids(store.conn)
    source = ids[keys[0]]
    assert all(ids[key] == source for key in keys)
    recordings = dict(store.conn.execute('SELECT identity_key,id FROM recordings'))
    updates, moves, splits = [], [], []
    if destination is None:
        splits.append((source, keys, {'name': 'New group', 'display': True}, None))
    else:
        for key in keys:
            updates.append((recordings[key], source, ids[destination], bytes(32), 1))
            moves.append((key, source, ids[destination], 'move'))
    with monkeypatch.context() as patch:
        patch.setattr(group_grooming, 'plan_batch', lambda *a, **kw: (
            [], updates, {'after': '', 'cycle': 1, 'at': now}, moves, splits))
        assert live_group_worker._groom_batch(store, now)
    return live_group_queries.member_keys(store.conn)


@pytest.mark.parametrize('active', [True, False])
def test_mix_support_follows_committed_move_split_and_join(file_backed_store, monkeypatch, active):
    store = file_backed_store
    account, keys, groups = _grouped_songs(store)
    monkeypatch.setattr('yt_playlist.library.listening_window.machine_timezone', lambda: 'UTC')
    rec_params.set_param(store, 'now_min_events', 2)
    for i in range(2):
        store.history.record_play_event(account, keys[i], f'v{i}', START + i * 60, source_timezone='UTC')
    now = START + (120 if active else 7200)
    assert mix_listening.prepare(store, now)

    def shares():
        return mix_listening.group_prior(store, group_viz.prepared(store), now)[0]

    first, second = groups[keys[0]], groups[keys[-1]]
    original = shares()
    assert set(original) == {first}
    advance = live_group_queries.advance

    def interrupted(*args, **kwargs):
        assert advance(*args, **kwargs)
        raise RuntimeError('stop before commit')

    with monkeypatch.context() as patch:
        patch.setattr(live_group_queries, 'advance', interrupted)
        with pytest.raises(RuntimeError, match='stop before commit'):
            _regroup(store, patch, now, keys[:1], keys[-1])
    assert shares() == original and live_group_queries.member_keys(store.conn) == groups
    coordinator = WorkerCoordinator(store)
    try:
        coordinator.submit(lambda: _regroup(store, monkeypatch, now, keys[:1], keys[-1])).result(15)
    finally:
        coordinator.shutdown()
        assert coordinator.join(5)
    moved = shares()
    assert set(moved) == {first, second}
    assert sum(moved.values()) == pytest.approx(original[first])
    split = _regroup(store, monkeypatch, now, [keys[0], keys[-1]])
    new = split[keys[0]]
    assert new not in (first, second)
    assert shares() == {first: moved[first], new: moved[second]}
    _regroup(store, monkeypatch, now, [keys[0], keys[-1]], keys[1])
    assert shares() == original


@pytest.mark.parametrize('age', [7, 120])
def test_earned_group_votes_follow_the_song_through_replay(file_backed_store, monkeypatch, age):
    store = file_backed_store
    account, keys, groups = _grouped_songs(store)
    for day in range(6):
        store.history.record_play_event(account, keys[0], 'v0', START + day * DAY, source_timezone='UTC')
    now = START + age * DAY
    old = 'group:' + groups[keys[0]]
    new = 'group:' + groups[keys[-1]]
    initial = _complete(store, now)
    assert initial['weights'][old] > 1.
    mix_listening.prepare(store, now)
    recent = mix_listening.recent_group_leans(store, now)
    _regroup(store, monkeypatch, now, keys[:1], keys[-1])
    assert permanent_taste.prepare(store, now, page_size=1)
    for _ in range(15):
        current = store.rec_proposals.get_proposals(PERMANENT_SURFACE)
        assert old not in current['facets']
        assert current['weights'][new] == initial['weights'][old]
        assert current['evidence'][new] == initial['evidence'][old]
        if not permanent_taste.prepare(store, now, page_size=1):
            break
    else:
        pytest.fail('replay did not finish')
    after = mix_listening.recent_group_leans(store, now)
    assert old not in after
    if age == 7:
        assert after[new] == recent[old] > 0
    else:
        assert new not in after


@pytest.mark.parametrize('age', [7, 120])
def test_joined_groups_share_one_vote_per_day_then_split_during_replay(file_backed_store, monkeypatch, age):
    store = file_backed_store
    account, keys, groups = _grouped_songs(store)
    for day in range(6):
        for i in (0, 4):
            store.history.record_play_event(account, keys[i], f'v{i}', START + day * DAY + i * 900,
                                            source_timezone='UTC')
    now = START + age * DAY
    first, second = ('group:' + groups[keys[i]] for i in (0, 4))
    initial = _complete(store, now)
    assert initial['weights'][first] == initial['weights'][second] > 1.
    _regroup(store, monkeypatch, now, keys[4:], keys[0])
    assert permanent_taste.prepare(store, now, page_size=2)
    joined = store.rec_proposals.get_proposals(PERMANENT_SURFACE)
    assert second not in joined['facets']
    assert joined['weights'][first] == initial['weights'][first]
    assert len(joined['evidence'][first]) == 6
    split = _regroup(store, monkeypatch, now, keys[:2])
    third = 'group:' + split[keys[0]]
    assert third not in (first, second)
    for _ in range(20):
        more = permanent_taste.prepare(store, now, page_size=2)
        result = store.rec_proposals.get_proposals(PERMANENT_SURFACE)
        assert second not in result['facets']
        for axis, key in ((first, keys[4]), (third, keys[0])):
            # Older plays hidden by the one-vote-per-day limit on a joined
            # group need a full pass to recover when those songs split.
            if age == 120 and more and axis not in result['weights']:
                continue
            assert result['weights'][axis] == initial['weights'][first]
            assert len(result['evidence'][axis]) == 6
            assert {event['key'] for event in result['evidence'][axis]} == {key}
        if not more:
            break
    else:
        pytest.fail('history did not settle after the split')


@pytest.mark.parametrize('age', [7, 120])
def test_return_to_original_group_during_replay_keeps_one_consistent_partition(file_backed_store, monkeypatch, age):
    store = file_backed_store
    account, keys, groups = _grouped_songs(store)
    now = START + age * DAY
    for day in range(6):
        store.history.record_play_event(account, keys[0], 'v0', START + day * DAY, source_timezone='UTC')
    assert permanent_taste.prepare(store, now, page_size=1)
    _regroup(store, monkeypatch, now, keys[:1], keys[-1])
    assert permanent_taste.prepare(store, now, page_size=1)
    _regroup(store, monkeypatch, now, keys[:1], keys[1])
    result = _complete(store, now, page_size=1)
    assert 'group:' + groups[keys[-1]] not in result['facets']
    assert result['facets']['group:' + groups[keys[0]]]['days'] == 6
