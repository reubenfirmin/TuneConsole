"""Live grooming advances input and exploration state with its edge proposal."""
import sqlite3
from dataclasses import replace

import pytest

from tests.test_music_api import song
from tests.enrichment_support import complete_entries
from yt_playlist.core.migrations import recording_neighbor_edges as edge_schema
from yt_playlist.rec import group_similarity, live_group_worker
from yt_playlist.repos import group_neighbor_inputs, recording_neighbor_edges


def _row(key, artist, version='test'):
    dimensions = len(group_similarity.DIMENSIONS)
    sound = group_similarity.Recording(
        key, 'house', 'electronic', None,
        (.5,) + (0,) * (dimensions - 1),
        (1,) + (0,) * (dimensions - 1), version)
    return group_similarity.likeness_recording(sound, artist=artist)


def test_changed_input_restarts_pair_exploration_without_losing_current_edge():
    evidence = [_row('a', 1), _row('b', 2)]
    library = {'a': (1, 1), 'b': (2, 2)}
    states = {1: (7, bytes(32), 5), 2: (7, bytes(32), 4)}

    def plan():
        return live_group_worker._revisions(
            evidence, library, {'a': 7, 'b': 7}, states.get, lambda _id: [], {7: 2}, set(),
            after='', cycle=0, now=5., batch=1)

    edges, updates, cursor, moves, fissions = plan()
    assert len(edges) == 1 and edges[0][0] == 1
    assert len(edges[0][1]) == 1 and edges[0][1][0][:2] == (1, 2)
    assert updates[0][:3] == (1, 7, 7)
    assert updates[0][4] == 1
    assert cursor == {'after': '', 'cycle': 0, 'at': 5.}
    assert moves == []
    assert fissions == []

    states[1] = (7, updates[0][3], 5)
    states[2] = (7, live_group_worker.group_graph._fingerprints(evidence)['b'], 4)
    assert plan()[1][0][4] == 6


def test_changed_input_preempts_older_sweep_position():
    evidence = [_row('a', 1), _row('b', 2), _row('c', 3)]
    library = {key: (place + 1, place + 1) for place, key in enumerate('abc')}
    fingerprints = live_group_worker.group_graph._fingerprints(evidence)
    states = {1: (7, fingerprints['a'], 2),
              2: (7, fingerprints['b'], 2),
              3: (7, bytes(32), 2)}

    edges, updates, cursor, _moves, _fissions = live_group_worker._revisions(
        evidence, library, {key: 7 for key in 'abc'}, states.get,
        lambda _id: [], {7: 3}, set(), after='', cycle=1, now=8., batch=2)

    assert [row[0] for row in edges] == [3, 1]
    assert [row[0] for row in updates] == [3, 1]
    assert cursor == {'after': 'a', 'cycle': 1, 'at': 8.}


def test_visited_unassigned_song_is_placed_on_rotating_sweep_without_an_input_change():
    evidence = [_row('a', 1), _row('b', 1)]
    library = {'a': (1, 1), 'b': (2, 1)}
    fingerprints = live_group_worker.group_graph._fingerprints(evidence)
    states = {1: (7, fingerprints['a'], 0), 2: (None, fingerprints['b'], 5)}
    _edges, updates, _cursor, moves, formations = live_group_worker._revisions(
        evidence, library, {'a': 7}, states.get, lambda _id: [], {7: 1}, set(),
        after='a', cycle=1, now=8., batch=1)
    assert updates[0][:3] == (2, None, 7)
    assert moves[0][:3] == ('b', None, 7)
    assert formations == []


def test_pending_replacement_audio_does_not_strand_linked_first_membership(monkeypatch):
    evidence = [_row('a', 1), _row('b', 1)]
    library = {'a': (1, 1), 'b': (2, 1)}
    fingerprints = live_group_worker.group_graph._fingerprints(evidence)
    states = {1: (7, fingerprints['a'], 0), 2: (None, fingerprints['b'], 5)}
    neighbors = lambda recording_id: [(1, .55, .18)] if recording_id == 2 else []
    monkeypatch.setattr(group_similarity, 'likeness_pairs',
                        lambda *_args: pytest.fail('Saved-link assignment must not rescore pending audio'))

    edges, updates, _cursor, moves, formations = live_group_worker._revisions(
        evidence, library, {'a': 7}, states.get, neighbors, {7: 1}, {2},
        after='', cycle=1, now=8., batch=1)

    assert updates[0][:3] == (2, None, 7)
    assert moves[0][:3] == ('b', None, 7)
    assert formations == []
    assert edges == []
    assert updates[0][3:] == (fingerprints['b'], 5)


def test_disconnected_first_membership_keeps_saved_visit_on_publication(store, monkeypatch):
    recording_id, _source = song(store, 'disconnected-grooming')
    key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?',
                             (recording_id,)).fetchone()[0]
    evidence = [_row(key, recording_id)]
    monkeypatch.setattr(live_group_worker.group_graph, '_evidence',
                        lambda _reader: (evidence, {key: (recording_id, recording_id)}))
    assert live_group_worker._groom_batch(store, 700.)
    state = live_group_worker.live_group_queries.member_states(store.conn)[recording_id]
    assert state[0] is not None
    assert state[1] == live_group_worker.group_graph._fingerprints(evidence)[key]
    assert state[2] == 1
    assert not recording_neighbor_edges.neighbors(store.conn, recording_id)
    assert len(live_group_worker.live_group_queries.definitions(store.conn)) == 1


def test_periodic_sweep_progresses_during_sustained_changed_inputs():
    library = {key: (place + 1, place + 1) for place, key in enumerate('abc')}
    unchanged = _row('c', 3)
    fingerprints = live_group_worker.group_graph._fingerprints([unchanged])
    states = {1: (7, bytes(32), 0), 2: (7, bytes(32), 0),
              3: (7, fingerprints['c'], 0)}
    cursor = {'after': '', 'cycle': 0}
    visited = []

    for turn in range(4):
        evidence = [_row('a', 1, f'new-{turn}'), _row('b', 2, f'new-{turn}'), unchanged]
        _edges, updates, cursor, _moves, _fissions = live_group_worker._revisions(
            evidence, library, {key: 7 for key in 'abc'}, states.get,
            lambda _id: [], {7: 3}, set(), after=cursor['after'],
            cycle=cursor['cycle'], now=float(turn + 1), batch=2)
        visited.extend(row[0] for row in updates)
        states.update({recording_id: (7, digest, next_cursor)
                       for recording_id, _old, _new, digest, next_cursor in updates})

    assert 3 in visited


def test_placement_compares_unlinked_group_peers(monkeypatch):
    evidence = [_row(key, number + 1) for number, key in enumerate('abcde')]
    library = {key: (number + 1, number + 1) for number, key in enumerate('abcde')}
    fingerprints = live_group_worker.group_graph._fingerprints(evidence)
    states = {number + 1: (7 if key == 'a' else 8, fingerprints[key], 0)
              for number, key in enumerate('abcde')}
    states[1] = (7, bytes(32), 0)
    linked = {peer: group_similarity.LikenessScore(.9, 1., ('independent_sound',))
              for peer in (1, 2)}
    monkeypatch.setattr(live_group_worker.group_neighbors, 'local_edges',
                        lambda *_args: (linked, 2))
    scored = set()
    original = group_similarity.likeness_pair

    def score(left, right):
        scored.update((left.sound.key, right.sound.key))
        return original(left, right)

    monkeypatch.setattr(group_similarity, 'likeness_pair', score)
    edges, updates, _cursor, _moves, _fissions = live_group_worker._revisions(
        evidence, library, {key: 7 if key == 'a' else 8 for key in 'abcde'},
        states.get, lambda _id: [], {7: 1, 8: 4}, set(), after='', cycle=0,
        now=8., batch=1)

    assert [update[0] for update in updates] == [1]
    assert {endpoint for _source, rows in edges for row in rows for endpoint in row[:2]} == {1, 2, 3}
    assert {'d', 'e'} <= scored


def test_one_endpoint_nomination_survives_other_endpoint_in_same_batch():
    conn = sqlite3.connect(':memory:')
    edge_schema.install(conn, None)
    edge = (1, 2, .398, .35, bytes(32), 5.)
    proposed = live_group_worker._coherent_edges([(1, (edge,)), (2, ())])

    for source, rows in proposed:
        recording_neighbor_edges.replace_incident(conn, source, rows)

    assert conn.execute('SELECT recording_a_id,recording_b_id,likeness '
                        'FROM recording_neighbor_edges').fetchall() == [(1, 2, .398)]


def test_replacement_audio_is_revisited_after_preparation_finishes():
    evidence = [_row('a', 1), _row('b', 2), _row('c', 3)]
    library = {key: (place + 1, place + 1) for place, key in enumerate('abc')}
    fingerprints = live_group_worker.group_graph._fingerprints(evidence)
    states = {1: (7, fingerprints['a'], 2),
              2: (7, bytes(32), 2),
              3: (7, fingerprints['c'], 2)}
    cursor = {'after': '', 'cycle': 0}

    visited = []
    for turn in range(3):
        _edges, updates, cursor, _moves, _fissions = live_group_worker._revisions(
            evidence, library, {key: 7 for key in 'abc'}, states.get,
            lambda _id: [], {7: 3}, {2}, after=cursor['after'],
            cycle=cursor['cycle'], now=float(turn + 1), batch=1)
        visited.extend(row[0] for row in updates)
        states.update({recording_id: (7, digest, next_cursor)
                       for recording_id, _old, _new, digest, next_cursor in updates})

    assert 2 not in visited
    assert cursor['cycle'] >= 1
    _edges, updates, _cursor, _moves, _fissions = live_group_worker._revisions(
        evidence, library, {key: 7 for key in 'abc'}, states.get,
        lambda _id: [], {7: 3}, set(), after=cursor['after'],
        cycle=cursor['cycle'], now=4., batch=2)
    assert updates[0][0] == 2


def test_queued_enrichment_keeps_sweep_capacity_during_continual_settled_changes():
    library = {key: (place + 1, place + 1) for place, key in enumerate('abcde')}
    states = {}
    cursor = {'after': '', 'cycle': 0}
    visited = set()
    queued = {1, 3, 4, 5}

    for turn in range(5):
        evidence = [_row(key, place + 1, f'new-{turn}' if key == 'b' else 'test')
                    for place, key in enumerate('abcde')]
        _edges, updates, cursor, _moves, _fissions = live_group_worker._revisions(
            evidence, library, {key: 7 for key in 'abcde'}, states.get,
            lambda _id: [], {7: 5}, set(), queued=queued, after=cursor['after'],
            cycle=cursor['cycle'], now=float(turn + 1), batch=2)
        # Settled changed input leads, but the queued songs get real visits,
        # rather than merely advancing the saved sweep cursor past them.
        assert updates[0][0] == 2
        assert len(updates) <= 2
        visited.update(row[0] for row in updates)
        states.update({recording_id: (7, digest, next_cursor)
                       for recording_id, _old, _new, digest, next_cursor in updates})

    assert visited == {1, 2, 3, 4, 5}
    assert cursor['cycle'] == 1


@pytest.mark.parametrize('queue', ('provider', 'musical_source', 'content'))
def test_already_queued_enrichment_allows_grooming_and_new_evidence_revisit(
        store, monkeypatch, queue):
    recording_id, _source = song(store, 'groom-existing-queue')
    # These jobs are waiting for later evidence, not the next runnable batch.
    complete_entries(store, [_source], now=1.)
    key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?',
                             (recording_id,)).fetchone()[0]
    with store.conn:
        store.conn.execute('UPDATE recordings SET content_pending_position=NULL')
        if queue == 'provider':
            store.conn.execute('INSERT INTO enrichment_provider_config('
                               'provider,fingerprint,status,cooldown_failures,cooldown_retry_at,cooldown_error) '
                               "VALUES ('deezer','review','available',1,10000,'rate limit')")
            store.conn.execute('''INSERT INTO enrichment_provider_state(
                recording_id,provider,cycle,at,status,failures,retry_at,error,queued)
                VALUES (?,'deezer',-1,0,'queued',0,0,'',1)''', (recording_id,))
        elif queue == 'musical_source':
            store.conn.execute('''INSERT INTO rec_musical_sources(
                source_key,provider,scope,entity_id,pending_position,pending_cursor)
                VALUES ('groom-source','test','recording',?,1,0)''', (key,))
            store.conn.execute('''INSERT INTO rec_musical_links(
                source_key,recording_id,delivery_id) VALUES ('groom-source',?,'delivery')''',
                (recording_id,))
        else:
            store.conn.execute('UPDATE recordings SET content_pending_position=1 WHERE id=?',
                               (recording_id,))
    assert group_neighbor_inputs.pending_grooming_evidence(store.conn) == {recording_id}
    evidence = [_row(key, recording_id)]
    monkeypatch.setattr(live_group_worker.group_graph, 'groom_due', lambda *_args: True)
    monkeypatch.setattr(live_group_worker.group_graph, '_evidence',
                        lambda _reader: (evidence, {key: (recording_id, recording_id)}))

    assert live_group_worker.groom_batch(store, 700.)
    state = live_group_worker.live_group_queries.member_states(store.conn)[recording_id]
    assert state[1] == live_group_worker.group_graph._fingerprints(evidence)[key]
    assert state[2] == 1

    # Another provider can still be queued when a completed update supplies
    # useful evidence. Its changed fingerprint must restart exploration now.
    evidence[0] = replace(evidence[0], sound=replace(
        evidence[0].sound, values=(.8,) + evidence[0].sound.values[1:]))
    assert live_group_worker.groom_batch(store, 701.)
    refreshed = live_group_worker.live_group_queries.member_states(store.conn)[recording_id]
    assert refreshed[1] != state[1]
    assert refreshed[1] == live_group_worker.group_graph._fingerprints(evidence)[key]
    assert refreshed[2] == 1
    assert group_neighbor_inputs.pending_grooming_evidence(store.conn) == {recording_id}


def test_queued_provider_batch_does_not_suppress_committed_grooming_evidence(store, monkeypatch):
    recordings = [song(store, f'lookahead-{index}')[0] for index in range(3)]
    store.settings.set_setting('enrich_batch_size', '1')
    with store.conn:
        store.conn.execute("INSERT INTO enrichment_provider_config(provider,fingerprint,status) "
                           "VALUES ('deezer','review','available')")
    batch = store.enrichment_queue.next_enrich_batch(1, providers=['deezer'], now=700.)
    assert len(batch) == 1
    upcoming = batch[0]['recording_id']
    peer, later = [recording_id for recording_id in recordings if recording_id != upcoming]
    with store.conn:
        store.conn.execute('''INSERT INTO rec_musical_sources(source_key,provider,scope,entity_id)
            VALUES ('shared-lookahead','test','artist','performer')''')
        store.conn.executemany('''INSERT INTO rec_musical_links(source_key,recording_id,delivery_id)
            VALUES ('shared-lookahead',?,'delivery')''', [(upcoming,), (peer,)])
    library = {key: (recording_id, recording_id) for recording_id, key in store.conn.execute(
        'SELECT id,identity_key FROM recordings')}
    evidence = [_row(key, recording_id) for key, (recording_id, _artist) in library.items()]
    monkeypatch.setattr(live_group_worker.group_graph, '_evidence', lambda _reader: (evidence, library))
    monkeypatch.setattr(live_group_worker.group_graph, 'groom_due', lambda *_args: True)

    assert live_group_worker.groom_batch(store, 700.)
    states = live_group_worker.live_group_queries.member_states(store.conn)
    assert all(states[recording][1] is not None for recording in (later, upcoming, peer))


def test_pending_grooming_evidence_uses_available_provider_and_preparation_queues():
    conn = sqlite3.connect(':memory:')
    conn.executescript('''
        CREATE TABLE recordings (id INTEGER, content_pending_position INTEGER);
        CREATE TABLE enrichment_provider_state (recording_id INTEGER, provider TEXT, queued INTEGER);
        CREATE TABLE enrichment_provider_config (provider TEXT, status TEXT);
        CREATE TABLE rec_musical_links (recording_id INTEGER, source_key TEXT);
        CREATE TABLE rec_musical_sources (source_key TEXT, pending_position INTEGER);
        INSERT INTO recordings VALUES (1,1),(2,NULL),(3,NULL),(4,NULL),(5,NULL);
        INSERT INTO enrichment_provider_config VALUES ('ready','available'),('disabled','disabled');
        INSERT INTO enrichment_provider_state VALUES (2,'ready',1),(3,'disabled',1);
        INSERT INTO rec_musical_links VALUES (4,'source'),(5,'done');
        INSERT INTO rec_musical_sources VALUES ('source',2),('done',NULL);
    ''')

    assert group_neighbor_inputs.pending_grooming_evidence(conn) == {1, 2, 4}


@pytest.mark.parametrize('invalid', ('deleted', 'merged'))
def test_publication_requires_real_canonical_recordings(invalid):
    conn = sqlite3.connect(':memory:')
    conn.executescript('''
        CREATE TABLE recordings (id INTEGER, redirect_recording_id INTEGER);
        INSERT INTO recordings VALUES (1,NULL),(2,NULL),(3,NULL);
    ''')
    require = live_group_worker.live_group_queries.require_current_recordings
    require(conn, (1, 2))
    if invalid == 'deleted':
        conn.execute('DELETE FROM recordings WHERE id=2')
    else:
        conn.execute('UPDATE recordings SET redirect_recording_id=3 WHERE id=2')
    require(conn, (1,))
    with pytest.raises(ValueError, match='deleted or merged'):
        require(conn, (1, 2))


@pytest.mark.parametrize('changed_selected', (False, True))
@pytest.mark.parametrize('changed_identity', (False, True))
def test_captured_recording_details_publish_even_after_a_key_correction(
        store, monkeypatch, changed_selected, changed_identity):
    selected, _source = song(store, 'groom-selected')
    complete_entries(store, [_source], now=1.)
    other, _source = song(store, 'groom-other')
    complete_entries(store, [_source], now=1.)
    key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?',
                             (selected,)).fetchone()[0]
    monkeypatch.setattr(live_group_worker.group_graph, 'groom_due', lambda *_args: True)
    monkeypatch.setattr(live_group_worker.group_neighbor_inputs,
                        'pending_grooming_evidence', lambda _conn: set())

    def evidence(_reader):
        target = selected if changed_selected else other
        field = 'identity_key' if changed_identity else 'title'
        store.conn.execute(f'UPDATE recordings SET {field}=? WHERE id=?',
                           ('Updated while grooming', target))
        store.conn.commit()
        return [_row(key, selected)], {key: (selected, selected)}

    monkeypatch.setattr(live_group_worker.group_graph, '_evidence', evidence)
    published = live_group_worker.groom_batch(store, 700.)

    assert published
    row = store.conn.execute('SELECT groomed_input_digest FROM group_members '
                             'WHERE recording_id=?', (selected,)).fetchone()
    assert row is not None and row[0] is not None


def test_group_balance_runs_before_individual_fit_polishing(monkeypatch):
    evidence = [_row(f'{place:03}', place + 1) for place in range(48)]
    library = {row.sound.key: (place + 1, place + 1) for place, row in enumerate(evidence)}
    memberships = {row.sound.key: 7 for row in evidence}
    states = {recording_id: (7, None, 0) for recording_id, _artist in library.values()}
    metadata = {row.sound.key: {'artist': f'Artist {place}'}
                for place, row in enumerate(evidence)}

    def no_individual_check(*_args, **_kwargs):
        pytest.fail('Individual fit checks must not veto or overlap this whole-group split')

    monkeypatch.setattr(live_group_worker.group_grooming, 'select_placement', no_individual_check)
    _edges, updates, _cursor, moves, fissions = live_group_worker._revisions(
        evidence, library, memberships, states.get, lambda _id: [], {7: 48, 8: 1, 9: 1},
        set(), after='', cycle=0, now=700., batch=8, metadata=metadata)

    assert len(fissions) == 1
    source, cohort, _description, _proposal = fissions[0]
    assert source == 7 and len(cohort) == 24
    assert moves == []
    assert len(updates) <= 8


def test_newly_queued_provider_work_keeps_committed_evidence_usable(store, monkeypatch):
    selected, _source = song(store, 'groom-queued-during-build')
    complete_entries(store, [_source], now=1.)
    key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?',
                             (selected,)).fetchone()[0]
    with store.conn:
        store.conn.execute('INSERT INTO enrichment_provider_config(provider,fingerprint,status) '
                           "VALUES ('deezer','review','available')")
        store.conn.execute('UPDATE recordings SET content_pending_position=NULL WHERE id=?',
                           (selected,))
    assert selected not in group_neighbor_inputs.pending_grooming_evidence(store.conn)
    monkeypatch.setattr(live_group_worker.group_graph, 'groom_due', lambda *_args: True)

    def evidence(_reader):
        with store.conn:
            store.conn.execute('''
                INSERT INTO enrichment_provider_state(
                    recording_id,provider,cycle,at,status,failures,retry_at,error,queued)
                VALUES (?,'deezer',-1,0,'queued',0,0,'',1)
            ''', (selected,))
        return [_row(key, selected)], {key: (selected, selected)}

    monkeypatch.setattr(live_group_worker.group_graph, '_evidence', evidence)
    assert live_group_worker.groom_batch(store, 700.)

    row = store.conn.execute('SELECT groomed_input_digest FROM group_members '
                             'WHERE recording_id=?', (selected,)).fetchone()
    assert row is not None and row[0] is not None


@pytest.mark.parametrize('queued', ('selected', 'peer', 'unrelated'))
@pytest.mark.parametrize('phase', ('evidence', 'after_guard'))
def test_provider_queue_changes_do_not_discard_a_grooming_turn(
        store, monkeypatch, queued, phase):
    recordings = {name: song(store, f'groom-race-{name}')[0]
                  for name in ('selected', 'peer', 'unrelated')}
    store.enrichment_queue.mark_recordings_enriched(recordings.values(), 1.)
    keys = {name: store.conn.execute('SELECT identity_key FROM recordings WHERE id=?',
                                    (recording_id,)).fetchone()[0]
            for name, recording_id in recordings.items()}
    if keys['peer'] < keys['selected']:
        for mapping in (keys, recordings):
            mapping['selected'], mapping['peer'] = mapping['peer'], mapping['selected']
    with store.conn:
        store.conn.execute('INSERT INTO enrichment_provider_config(provider,fingerprint,status) '
                           "VALUES ('deezer','review','available')")
        store.conn.execute('UPDATE recordings SET content_pending_position=NULL')

    def queue_work():
        with store.conn:
            store.conn.execute('''
                INSERT INTO enrichment_provider_state(
                    recording_id,provider,cycle,at,status,failures,retry_at,error,queued)
                VALUES (?,'deezer',-1,0,'queued',0,0,'',1)
            ''', (recordings[queued],))

    monkeypatch.setattr(live_group_worker.group_graph, 'groom_due', lambda *_args: True)

    def evidence(_reader):
        if phase == 'evidence':
            queue_work()
        return ([_row(keys[name], recording_id)
                 for name, recording_id in recordings.items() if name != 'unrelated'],
                {keys[name]: (recording_id, recording_id)
                 for name, recording_id in recordings.items()})

    # Exercise a real scored peer without selecting it for its own update.
    original = live_group_worker._revisions
    monkeypatch.setattr(live_group_worker, '_revisions',
                        lambda *args, **kwargs: original(*args, **kwargs, batch=1))
    monkeypatch.setattr(live_group_worker.group_graph, '_evidence', evidence)

    def describe(*_args, **_kwargs):
        if phase == 'after_guard':
            queue_work()
        return {}

    monkeypatch.setattr(live_group_worker.group_names, 'refreshed_live', describe)
    published = live_group_worker.groom_batch(store, 700.)
    assert published
    rows = store.conn.execute('SELECT groomed_input_digest FROM group_members '
                              'WHERE groomed_input_digest IS NOT NULL').fetchall()
    assert len(rows) == 1
    progress = live_group_worker.group_graph._cursor(store)
    assert progress['at'] == 700.
    assert progress['window_at'] == 700. and progress['runtime'] > 0

    # Completion alone does not invalidate musical evidence either.
    with store.conn:
        store.conn.execute("UPDATE enrichment_provider_state SET queued=0,status='found'")
    monkeypatch.setattr(live_group_worker.group_graph, '_evidence',
                        lambda _reader: (
                            [_row(keys[name], recording_id)
                             for name, recording_id in recordings.items() if name != 'unrelated'],
                            {keys[name]: (recording_id, recording_id)
                             for name, recording_id in recordings.items()}))
    monkeypatch.setattr(live_group_worker.group_names, 'refreshed_live', lambda *_a, **_kw: {})
    assert live_group_worker.groom_batch(store, 701.)


@pytest.mark.parametrize('changed_selected', (False, True))
def test_enrichment_source_write_does_not_discard_completed_grooming(
        store, monkeypatch, changed_selected):
    selected, _selected_entry = song(store, 'groom-source-selected')
    other, _other_entry = song(store, 'groom-source-other')
    complete_entries(store, [_selected_entry, _other_entry], now=1.)
    key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?',
                             (selected,)).fetchone()[0]
    with store.conn:
        store.conn.execute('INSERT INTO rec_musical_sources(source_key,provider,scope,entity_id) '
                           "VALUES ('selected-source','test','recording',?)", (key,))
        store.conn.execute('INSERT INTO rec_musical_sources(source_key,provider,scope,entity_id) '
                           "VALUES ('other-source','test','recording','other')")
        store.conn.execute('INSERT INTO rec_musical_links(source_key,recording_id,delivery_id) '
                           "VALUES ('selected-source',?,'selected-delivery')", (selected,))
        store.conn.execute('INSERT INTO rec_musical_links(source_key,recording_id,delivery_id) '
                           "VALUES ('other-source',?,'other-delivery')", (other,))
    monkeypatch.setattr(live_group_worker.group_graph, 'groom_due', lambda *_args: True)
    monkeypatch.setattr(live_group_worker.group_neighbor_inputs,
                        'pending_grooming_evidence', lambda _conn: set())
    captured = []

    def evidence(reader):
        revision = reader.conn.execute('SELECT revision FROM rec_musical_sources '
                                       "WHERE source_key='selected-source'").fetchone()[0]
        rows = [_row(key, selected, str(revision))]
        captured.append(live_group_worker.group_graph._fingerprints(rows)[key])
        return rows, {key: (selected, selected)}

    monkeypatch.setattr(live_group_worker.group_graph, '_evidence', evidence)

    def enrich_after_guard(*_args, **_kwargs):
        source = 'selected-source' if changed_selected else 'other-source'
        store.conn.execute('UPDATE rec_musical_sources SET revision=revision+1 '
                           'WHERE source_key=?', (source,))
        store.conn.commit()
        return {}

    monkeypatch.setattr(live_group_worker.group_names, 'refreshed_live', enrich_after_guard)
    published = live_group_worker.groom_batch(store, 701.)

    assert published
    state = live_group_worker.live_group_queries.member_states(store.conn)[selected]
    assert state[1] == captured[0]

    # Publish the captured measurement first, then refine from the committed
    # update on the next cycle. Updating an unrelated source changes neither.
    monkeypatch.setattr(live_group_worker.group_names, 'refreshed_live', lambda *_a, **_kw: {})
    assert live_group_worker.groom_batch(store, 702.)
    current = live_group_worker.live_group_queries.member_states(store.conn)[selected]
    assert current[1] == captured[1]
    assert (captured[1] != captured[0]) is changed_selected
