"""Fresh grouping retains flat, current identities and leaves unknown songs open."""
import json
import sqlite3
from types import SimpleNamespace

from yt_playlist.rec import live_group_seed


def test_first_partition_keeps_only_leaves_and_reuses_no_parent(monkeypatch):
    evidence = [SimpleNamespace(sound=SimpleNamespace(key=key))
                for key in ('a', 'b', 'c', 'unknown')]
    result = {'nodes': [
        {'index': 0, 'leaf': False, 'rows': [0, 1, 2]},
        {'index': 1, 'leaf': True, 'rows': [0, 1]},
        {'index': 2, 'leaf': True, 'rows': [2]},
    ], 'edges': [(0, 1, .8, .7), (1, 2, .3, .4)]}
    monkeypatch.setattr(live_group_seed.group_discovery, 'discover', lambda _rows: result)
    monkeypatch.setattr(live_group_seed.group_names, 'name_groups',
                        lambda *_args, **_kwargs: {
                            1: {'name': 'Rock', 'subtitle': 'Artist A', 'genres': [],
                                'families': [], 'display': False},
                            2: {'name': 'Rock', 'subtitle': 'Artist B', 'genres': [],
                                'families': [], 'display': False}})
    prepared = live_group_seed.plan(evidence)
    assert len(prepared) == 2
    assert {item[0]['name'] for item in prepared} == {'Rock', 'Rock (Artist B)'}
    assert all(item[0]['display'] for item in prepared)
    assert prepared[0][0]['rep_keys'] == ['a', 'b']

    conn = sqlite3.connect(':memory:')
    conn.execute('''CREATE TABLE taste_groups(id INTEGER PRIMARY KEY,external_key TEXT UNIQUE,
        created_at REAL,current_definition TEXT)''')
    conn.execute('CREATE TABLE group_members(recording_id INTEGER PRIMARY KEY,group_id INTEGER)')
    conn.executemany('INSERT INTO group_members(recording_id) VALUES(?)',
                     [(1,), (2,), (3,), (4,)])
    library = {key: (index, None) for index, key in enumerate(('a', 'b', 'c', 'unknown'), 1)}
    assert live_group_seed.publish(conn, prepared, library, 1.)
    assert not live_group_seed.publish(conn, prepared, library, 2.)
    assert conn.execute('SELECT count(*) FROM taste_groups').fetchone()[0] == 2
    assert conn.execute('SELECT group_id FROM group_members WHERE recording_id=4').fetchone()[0] is None
    assert [json.loads(row[0])['name'] for row in conn.execute(
        'SELECT current_definition FROM taste_groups ORDER BY id')] == ['Rock', 'Rock (Artist B)']
