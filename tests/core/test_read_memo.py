from contextlib import closing
import sqlite3

import pytest

from tests.store_fixture_support import bounded_consumer_schema, initialize_consumer
from yt_playlist.core.store import Store


@pytest.fixture(scope='module')
def _pristine_current_schema():
    with bounded_consumer_schema(()) as schema:
        yield schema


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    """Memo invalidation exercises SQL admission, without an HTTP lifecycle."""


def test_read_views_read_current_inputs_and_release_admission(store):
    from yt_playlist.core.db_reads import MAX_READERS
    store.settings.set_setting('tracked-input', 'old')
    calls = []
    def read(reader):
        def calculate():
            calls.append(True)
            return [reader.settings.get_setting('tracked-input')]
        return reader.memoized_read('tracked-example', calculate)
    with store.read_view() as reader:
        assert read(reader) == ['old']
    store.settings.set_setting('unrelated', 'changed')
    with store.read_view() as reader:
        assert read(reader) == ['old']
        assert len(calls) == 2
    store.settings.set_setting('tracked-input', 'new')
    with pytest.raises(ValueError, match='stop'):
        with store.read_view() as reader:
            assert read(reader) == ['new']
            raise ValueError('stop')
    assert len(calls) == 3
    for _ in range(MAX_READERS):
        assert store._analytics_readers.acquire(blocking=False)
    assert not store._analytics_readers.acquire(blocking=False)
    for _ in range(MAX_READERS):
        store._analytics_readers.release()


@pytest.mark.parametrize('function', ['json_each', 'json_tree'])
def test_json_expansion_reuses_only_unchanged_input_values(store, function):
    store.settings.set_setting('json-input', '["first"]')
    calls = []

    def read(reader):
        def calculate():
            calls.append(True)
            payload = reader.settings.get_setting('json-input')
            return [row[0] for row in reader.conn.execute(
                f"SELECT value FROM {function}(?) WHERE type='text'", (payload,))]
        return reader.memoized_read('json-values', calculate)

    with store.read_snapshot() as snapshot:
        assert read(snapshot.store) == ['first']
    store.settings.set_setting('unrelated', 'changed')
    with store.read_snapshot() as snapshot:
        assert read(snapshot.store) == ['first']
    assert len(calls) == 1
    store.settings.set_setting('json-input', '["second"]')
    with store.read_snapshot() as snapshot:
        assert read(snapshot.store) == ['second']
    assert len(calls) == 2


def test_composed_read_reuses_detached_results_only_within_its_pinned_view(store):
    store.settings.set_setting('input', 'old')
    calls = []
    def calculate(reader):
        def prepare():
            calls.append(True)
            return {'items': [reader.settings.get_setting('input')]}
        return reader.memoized_read('example', prepare)
    with store.read_view(pinned=True) as reader:
        first = calculate(reader)
        first['items'].append('caller mutation')
        store.settings.set_setting('input', 'new')
        with reader.read_view() as nested:
            assert calculate(nested) == {'items': ['old']}
        assert calculate(reader) == {'items': ['old']}
        assert len(calls) == 1
    with store.read_view() as reader:
        assert calculate(reader) == {'items': ['new']}
    assert len(calls) == 2


def test_pinned_read_reuse_never_borrows_newer_snapshot_inputs(store):
    store.settings.set_setting('input', 'old')
    calls = []

    def read(reader):
        def prepare():
            calls.append(True)
            return {'value': reader.settings.get_setting('input')}
        return reader.memoized_read('pinned-input', prepare)

    with store.read_snapshot() as older:
        assert read(older.store) == {'value': 'old'}
        store.settings.set_setting('input', 'new')
        assert read(older.store) == {'value': 'old'}
        assert len(calls) == 1
        with store.read_snapshot() as newer:
            assert read(newer.store) == {'value': 'new'}
            assert read(older.store) == {'value': 'old'}
            assert read(newer.store) == {'value': 'new'}
            assert not older.publish(lambda: pytest.fail('Stale inputs were published'))
    with store.read_snapshot() as newest:
        assert read(newest.store) == {'value': 'new'}


def test_committed_preparation_shares_memo_and_sees_later_commits(file_backed_store):
    store = file_backed_store
    store.settings.set_setting('prepared-input', 'old')
    calls = []

    def read(reader):
        def prepare():
            calls.append(True)
            return reader.settings.get_setting('prepared-input')
        return reader.memoized_read('prepared-result', prepare)

    with store.read_snapshot() as snapshot:
        assert read(snapshot.store) == 'old'
    with store.read_view(preparation=True) as reader:
        assert not reader.conn.in_transaction
        assert read(reader) == 'old'
        assert len(calls) == 1
        store.settings.set_setting('prepared-input', 'new')
        assert read(reader) == 'new'
    with store.read_view(preparation=True) as reader:
        assert read(reader) == 'new'
    with store.read_snapshot() as snapshot:
        assert read(snapshot.store) == 'new'
    assert len(calls) == 3


def test_cache_hit_keeps_publication_dependencies_and_scopes_settings(store):
    store.settings.set_setting("input", "old")
    calls = []
    def calculate(reader):
        def prepare():
            calls.append(True)
            return reader.settings.get_setting("input")
        return reader.memoized_read("example", prepare)
    with store.read_snapshot() as snapshot:
        assert calculate(snapshot.store) == "old"
    store.settings.set_setting("unrelated", "new")
    with store.read_snapshot() as snapshot:
        assert calculate(snapshot.store) == "old"
        assert len(calls) == 1
        store.settings.set_setting("input", "new")
        assert not snapshot.publish(lambda: None)
    with store.read_snapshot() as snapshot:
        assert calculate(snapshot.store) == "new"
    assert len(calls) == 2


def test_nested_captures_retain_overlapping_dependencies(store):
    store.settings.set_setting("input", "old")
    with store.read_snapshot() as snapshot:
        reader = snapshot.store
        reader.settings.get_setting("input")
        reader.memoized_read("inner", lambda: reader.settings.get_setting("input"))
        assert reader.memoized_read("outer", lambda: reader.memoized_read(
            "inner", lambda: reader.settings.get_setting("input"))) == "old"
    store.settings.set_setting("input", "new")
    with store.read_snapshot() as snapshot:
        reader = snapshot.store
        assert reader.memoized_read("outer", lambda: reader.memoized_read(
            "inner", lambda: reader.settings.get_setting("input"))) == "new"


def test_version_policy_observes_listener_corrections_and_detaches_results(store, monkeypatch):
    from yt_playlist.repos import recording_relationships
    from yt_playlist.util.version_policy import VersionSelection

    keys = []
    for video in ('original', 'remix'):
        source = store.tracks.upsert_track(video, video, 'Artist', available=True)
        keys.append(store.tracks.catalog_subject(source)['identity_key'])
    store.tracks.edit_recording_relationships('remix', 'link', kind='remix_of',
                                             other_video='original', now=20)
    calls = []
    original = recording_relationships.policy

    def counted(conn):
        calls.append(True)
        return original(conn)

    monkeypatch.setattr(recording_relationships, 'policy', counted)

    def read(destination=()):
        with store.read_view(pinned=True) as reader:
            return reader.tracks.version_policy(destination=destination)

    first = read([keys[0]])
    assert not VersionSelection(first).permits(keys[1])
    first['confirmed_memberships'].clear()
    first['destination_recordings'].append('caller mutation')
    store.settings.set_setting('unrelated-home-input', 'changed')
    second = read([keys[1]])
    assert second['destination_recordings'] == [keys[1]]
    assert not VersionSelection(second).permits(keys[0])
    assert len(calls) == 2

    group = next(row for row in store.tracks.recording_relationships('remix')['relationships']
                 if row['kind'] == 'version_group')
    store.tracks.edit_recording_relationships('remix', 'split', relationship=group['id'], now=21)
    split = read([keys[0]])
    assert VersionSelection(split).permits(keys[1])
    assert split['membership_revision'] != second['membership_revision']
    assert len(calls) == 3
    batch = store.tracks.recording_relationships('remix')['undo_batches'][0]
    store.tracks.edit_recording_relationships('remix', 'undo', batch=batch, now=22)
    assert not VersionSelection(read([keys[0]])).permits(keys[1])
    assert len(calls) == 4


def test_home_group_reads_refresh_after_definition_edge_membership_and_library_changes(store, monkeypatch):
    from tests.recommendation_support import seed_compact_group_history
    from yt_playlist.rec import group_viz
    from yt_playlist.repos import live_group_queries, recording_neighbor_edges, track_sources

    assert not group_viz.available(store)
    seed_compact_group_history(store)
    with store.conn:
        sources = [track_sources.create(store.conn, rid, f'video-{rid}', None, 'Song', 'Artist')
                   for rid in (1, 2)]
        track_sources.save_to_library(store.conn, sources, 1., origin='local_music')
        recording_neighbor_edges.update_pairs(store.conn, put=[(1, 2, .4, .8, bytes(32), 1.)])
    calls = []
    for name in ('definitions', 'adjacency_map'):
        original = getattr(live_group_queries, name)

        def counted(conn, original=original, name=name):
            calls.append(name)
            return original(conn)

        monkeypatch.setattr(live_group_queries, name, counted)

    def read():
        with store.read_view(pinned=True) as reader:
            assert group_viz.available(reader)
            return (group_viz.prepared(reader), reader.memoized_read('current-group-adjacency',
                    lambda: live_group_queries.adjacency_map(reader.conn)))

    head, adjacent = read()
    first, second = [group['id'] for group in head['groups']]
    assert adjacent == {first: [(second, pytest.approx(.4), pytest.approx(.8))],
                        second: [(first, pytest.approx(.4), pytest.approx(.8))]}
    assert read() == (head, adjacent)
    assert calls == ['definitions', 'adjacency_map'] * 2
    with store.conn:
        store.conn.execute('UPDATE taste_groups SET current_definition=? WHERE id=?',
                           ('{"name":"Renamed","rep_keys":["one"]}', first))
    assert read()[0]['groups'][0]['name'] == 'Renamed'
    with store.conn:
        recording_neighbor_edges.update_pairs(store.conn, put=[(1, 2, .7, .9, bytes(32), 2.)])
    assert read()[1][first] == [(second, pytest.approx(.7), pytest.approx(.9))]
    with store.conn:
        store.conn.execute('UPDATE group_members SET group_id=? WHERE recording_id=1', (second,))
    head, adjacent = read()
    assert [(group['id'], group['size']) for group in head['groups']] == [(second, 2)]
    assert adjacent == {}
    with store.conn:
        track_sources.remove_from_library(store.conn, 'video-1')
    assert [(group['id'], group['size']) for group in read()[0]['groups']] == [(second, 1)]


def test_external_commit_during_reader_pinning_cannot_reuse_old_result(
        tmp_path, _pristine_current_schema, monkeypatch):
    path = tmp_path / "state.db"
    store = Store(path)
    store.conn.execute('PRAGMA synchronous=OFF')
    initialize_consumer(store, _pristine_current_schema)
    store.settings.set_setting("input", "old")
    def calculate(reader):
        return reader.memoized_read("example", lambda: reader.settings.get_setting("input"))
    try:
        with store.read_snapshot() as snapshot:
            assert calculate(snapshot.store) == "old"
        original = Store._configure_connection
        written = []
        def configure(reader):
            original(reader)
            def on_pin(sql):
                if sql == "SELECT 1 FROM settings LIMIT 1" and not written:
                    with closing(sqlite3.connect(path)) as other, other:
                        other.execute("UPDATE settings SET value='new' WHERE key='input'")
                    written.append(True)
            reader.conn.set_trace_callback(on_pin)
        monkeypatch.setattr(Store, "_configure_connection", configure)
        with store.read_snapshot() as snapshot:
            assert calculate(snapshot.store) == "new"
        assert written
    finally:
        store.conn.close()
