"""The flat cutover keeps current membership and unrelated historical picks."""
from yt_playlist.core import sqlite as sqlite3
from types import SimpleNamespace

import pytest

from yt_playlist.core import destination_schema
from yt_playlist.core.migrations import live_taste_groups
from yt_playlist.composition import recurring_choice_composition
from yt_playlist.rec import group_viz, transient
from yt_playlist.repos import live_group_queries, recommendation_pool_membership


def test_current_flat_schema_starts_without_groups():
    conn = sqlite3.connect(':memory:')
    conn.execute('PRAGMA foreign_keys=ON')
    for statement in destination_schema.statements():
        conn.execute(statement)

    live_taste_groups.validate(conn)

    assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    assert live_group_queries.definitions(conn) == []
    assert group_viz.current_head(conn) is None
    assert live_group_queries.adjacent_groups(conn, 1) == []


def test_flat_upgrade_keeps_leaf_identity_and_ungrouped_library_gaps(monkeypatch):
    conn = sqlite3.connect(':memory:')
    conn.executescript('''
        CREATE TABLE recordings(id INTEGER PRIMARY KEY,identity_key TEXT NOT NULL);
        INSERT INTO recordings VALUES(1,'one'),(2,'gap');
        CREATE TABLE taste_groups(id INTEGER PRIMARY KEY,external_key TEXT NOT NULL,
                                  legacy_mode_id INTEGER,created_at REAL NOT NULL);
        INSERT INTO taste_groups VALUES(10,'leaf',NULL,1.),(20,'former-parent',NULL,1.),
                                       (30,'legacy:7',7,1.),(50,'never-published',NULL,1.);
        CREATE TABLE playlists(id INTEGER PRIMARY KEY,picked_mode_id INTEGER REFERENCES taste_groups(id));
        INSERT INTO playlists VALUES(1,30);
        CREATE TABLE group_generations(id INTEGER PRIMARY KEY,is_active INTEGER);
        INSERT INTO group_generations VALUES(1,1),(2,0);
        CREATE TABLE group_versions(id INTEGER PRIMARY KEY,group_id INTEGER,
            generation_id INTEGER,leaf INTEGER,position INTEGER,legacy INTEGER,
            definition_filename TEXT,definition_digest TEXT,definition_bytes INTEGER,
            definition_offset INTEGER);
        INSERT INTO group_versions VALUES(11,10,1,1,0,0,'file','digest',1,29),
                                         (12,20,1,0,1,0,'file','digest',1,29),
                                         (13,20,2,1,0,0,'file','digest',1,29);
        CREATE TABLE group_members(group_version_id INTEGER,recording_id INTEGER);
        INSERT INTO group_members VALUES(11,1),(12,1),(13,2);
        CREATE TABLE recommendation_generations(id INTEGER PRIMARY KEY,external_key TEXT,
            policy_version TEXT,group_generation_id INTEGER,output_digest TEXT,
            bundle_required INTEGER,input_revision INTEGER,revision_reason TEXT,created_at REAL);
        INSERT INTO recommendation_generations VALUES(1,'saved','policy',1,'digest',0,0,NULL,1.);
        CREATE TRIGGER immutable_recommendation_generation BEFORE UPDATE OF id,external_key,
            policy_version,group_generation_id,output_digest,bundle_required,input_revision,
            revision_reason,created_at ON recommendation_generations
            BEGIN SELECT RAISE(ABORT,'immutable'); END;
        CREATE INDEX ix_recommendation_generation_group ON
            recommendation_generations(group_generation_id,id) WHERE group_generation_id IS NOT NULL;
        CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
        INSERT INTO settings VALUES('musical_group_evidence:pending:one','[]'),
                                   ('rec_group_shadow_checkpoint','{}'),
                                   ('user_setting','kept');
    ''')
    monkeypatch.setattr(live_taste_groups, 'LIBRARY_RECORDINGS_SQL',
                        'SELECT id recording_id,identity_key FROM recordings')
    monkeypatch.setattr(live_group_queries, 'LIBRARY_RECORDINGS_SQL',
                        'SELECT id recording_id,identity_key FROM recordings WHERE id<>4')
    monkeypatch.setattr(live_taste_groups.legacy_group_documents, 'read',
                        lambda *_args: {'name': 'Likeness cluster', 'display': True,
                                        'genres': [['House', 1.]], 'rep_keys': ['one']})

    live_taste_groups.install(conn, None)
    live_taste_groups.validate(conn)

    from yt_playlist.core.migrations import taste_group_and_graduation_cutover

    conn.executescript('''
        CREATE TABLE taste_axes(id INTEGER PRIMARY KEY, graduation_history TEXT NOT NULL DEFAULT '[]');
        CREATE VIEW taste_axis_graduations AS SELECT 1;
    ''')
    with conn:
        taste_group_and_graduation_cutover.install(conn, None)
        taste_group_and_graduation_cutover.validate(conn)
        live_taste_groups.validate(conn)

    assert conn.execute('SELECT recording_id,group_id,exploration_cursor FROM group_members '
                        'ORDER BY recording_id').fetchall() == [(1, 10, 0), (2, None, 0)]
    assert live_group_queries.member_keys(conn) == {'one': 'leaf'}
    assert live_group_queries.membership_ids(conn) == {'one': 10}
    assert live_group_queries.definitions(conn)[0]['name'] == 'Likeness cluster'
    head = group_viz.current_head(conn)
    assert head == {'groups': live_group_queries.definitions(conn)}
    assert 'generation' not in head
    plays = SimpleNamespace(current={'one': 100.}, today={'one': 100.},
                            current_weights={}, today_weights={})
    current, today = group_viz.leaf_readings(
        100., head, live_group_queries.member_keys(conn), plays, 1, 24.)
    assert current[0] == today[0] == {'leaf': 1.}
    facts = group_viz.layer_facts(100., head, live_group_queries.member_keys(conn),
                                  plays, half=24., minimum=1)
    assert facts['now']['segments'][0]['mode_id'] == 'leaf'
    assert facts['permanent']['n'] == 1
    reader = SimpleNamespace(_read_only=True, conn=conn,
        rec_query=SimpleNamespace(track_genres=lambda _keys: {}, track_decades=lambda _keys: {},
                                  track_artists=lambda _keys: {}),
        genres=SimpleNamespace(feature_axes=lambda _values: {}))
    assert transient.facets_for(reader, ['one', 'gap'], include_groups=True) == {
        'group:leaf': ['one']}
    recurring_reader = SimpleNamespace(conn=conn,
        rec_query=SimpleNamespace(years_for=lambda _keys: {'one': 1984}),
        genres=SimpleNamespace(feature_axes=lambda _labels: {}))
    facets = recurring_choice_composition._mix_facets(recurring_reader, {
        'contexts': {'hour=8': {'effects': {'era:1980': 1.}, 'aliases': {}}}})
    assert facets == {'leaf': {'era:1980': 1.}}
    assert conn.execute('SELECT picked_mode_id FROM playlists').fetchone()[0] == 30
    assert conn.execute('SELECT id FROM taste_groups ORDER BY id').fetchall() == [
        (10,), (20,), (30,)]
    assert conn.execute('SELECT value FROM settings WHERE key=?', ('user_setting',)).fetchone()[0] == 'kept'
    assert conn.execute('SELECT count(*) FROM settings WHERE key GLOB ?',
                        ('musical_group_evidence:*',)).fetchone()[0] == 0
    assert 'group_generation_id' not in [row[1] for row in
                                         conn.execute('PRAGMA table_info(recommendation_generations)')]

    conn.execute("INSERT INTO taste_groups(id,external_key,created_at,name,display) "
                 "VALUES (40,'neighbor',2.,'Neighbor',1)")
    conn.execute("INSERT INTO recordings VALUES(3,'three'),(4,'outside-library')")
    live_group_queries.ensure_scoped_rows(conn)
    assert conn.execute('SELECT recording_id FROM group_members ORDER BY recording_id').fetchall() == [
        (1,), (2,), (3,)]
    assert live_group_queries.advance(conn, 3, None, destination=40,
                                      digest=bytes(32), cursor=0)
    # A stale membership outside Library must not create an adjacent group.
    conn.execute('INSERT INTO group_members(recording_id,group_id) VALUES(4,40)')
    conn.execute('''CREATE TABLE recording_neighbor_edges(recording_a_id INTEGER,
        recording_b_id INTEGER,likeness REAL,evidence_support REAL)''')
    conn.executemany('INSERT INTO recording_neighbor_edges VALUES(?,?,?,?)',
                     [(1, 3, .4, .8), (1, 4, .99, 1.), (2, 3, .9, 1.)])
    adjacent = live_group_queries.adjacent_groups(conn, 10)
    assert len(adjacent) == 1 and adjacent[0] == pytest.approx((40, .4, .8))
    adjacency = live_group_queries.adjacency_map(conn)
    assert len(adjacency[10]) == len(adjacency[40]) == 1
    assert adjacency[10][0] == pytest.approx((40, .4, .8))
    assert adjacency[40][0] == pytest.approx((10, .4, .8))
    assert not live_group_queries.advance(conn, 1, 20, destination=40,
                                          digest=bytes(32), cursor=1)
    assert live_group_queries.advance(conn, 1, 10, destination=40,
                                      digest=bytes(32), cursor=1)
    assert live_group_queries.member_keys(conn) == {'one': 'neighbor', 'three': 'neighbor'}
    assert live_group_queries.group_for_recording(conn, 1) == (40, bytes(32), 1)
    assert live_group_queries.member_states(conn)[1] == (40, bytes(32), 1)
    assert live_group_queries.adjacent_groups(conn, 10) == []
    assert live_group_queries.adjacency_map(conn) == {}
    formed = live_group_queries.create_group(conn, {'name': 'New likeness pocket'}, 3.)
    live_group_queries.move_cohort(conn, [1, 3], 40, formed)
    assert live_group_queries.group_for_recording(conn, 1) == (formed, None, 0)
    assert live_group_queries.group_for_recording(conn, 3) == (formed, None, 0)
    assert live_group_queries.definitions(conn)[-1]['name'] == 'New likeness pocket'
    formed_key = conn.execute('SELECT external_key FROM taste_groups WHERE id=?', (formed,)).fetchone()[0]
    assert live_group_queries.recording_groups(conn) == {1: (formed_key,), 3: (formed_key,)}
    assert conn.execute('SELECT count(*) FROM recommendation_generations').fetchone()[0] == 1

    # Pool rank remains stable while the live group moves. A stale membership
    # row outside Library must not enter a mix, even when it has a pool rank.
    monkeypatch.setattr(recommendation_pool_membership, 'RECORDINGS_SQL',
                        'SELECT id recording_id,identity_key FROM recordings WHERE id<>4')
    conn.execute('''CREATE TABLE recommendation_candidates(pool_id INTEGER,recording_id INTEGER,
        order_key REAL,score REAL,intensity_band INTEGER,genre_key TEXT)''')
    conn.execute(next(sql for sql in destination_schema.statements()
                      if sql.startswith('CREATE VIEW resolved_recommendation_candidates ')))
    conn.execute('''CREATE INDEX ix_recommendation_radio_band
        ON recommendation_candidates(pool_id,intensity_band,genre_key,order_key,recording_id)
        WHERE intensity_band IS NOT NULL''')
    conn.executemany('INSERT INTO recommendation_candidates VALUES(?,?,?,?,?,?)',
                     [(7, 4, 0, .99, 12, 'house'), (7, 3, 1, .8, 12, 'house'),
                      (7, 1, 2, .7, 12, 'house')])
    conn.row_factory = sqlite3.Row
    assert [row['recording_id'] for row in recommendation_pool_membership.page(
        conn, 7, group_key='neighbor', band=12)] == []
    assert [row['recording_id'] for row in recommendation_pool_membership.page(
        conn, 7, group_key=formed_key, band=12)] == [3, 1]
