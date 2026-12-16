"""Populated event conversion preserves facts, provenance and recording references."""
from contextlib import closing
import json
import shutil
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular, schema_bootstrap, listening_event_fields
from yt_playlist.repos import mood, player_event_fields
from yt_playlist.repos.state_document_files import Owner, PLAYBACK


@pytest.fixture(scope='module')
def event_predecessor(tmp_path_factory):
    path = tmp_path_factory.mktemp('listening-event-predecessor') / 'state.db'
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            conn.execute('BEGIN')
            schema_bootstrap.install_release(conn, 1.)
        boundary = next(i for i, change in enumerate(regular.CHANGES)
                        if change.name == listening_event_fields.NAME)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn)
    return path


@pytest.fixture
def event_database(tmp_path, event_predecessor):
    path = tmp_path / 'state.db'
    shutil.copyfile(event_predecessor, path)
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            conn.execute("INSERT INTO accounts(id,label) VALUES (1,'Migration account')")
            conn.execute("INSERT INTO recordings(id,identity_key) VALUES (1,'first'),(2,'second')")
        yield conn, path


def populate(conn):
    events = {
        1: ('tick', {'capture_id': 'tick-one', 'state': 'playing', 'volume': .5,
                     'muted': False, 'tabMuted': True, 'paused': False, 'shuffle': True, 'repeat': 'all'}),
        2: ('next', {'rating_advance': True}),
        3: ('bye', {'continuation': True}),
        4: ('ended', {'outputEnded': True}),
        5: ('listen_start', {'rating': 'INDIFFERENT', 'album': True}),
        6: ('rate', {'url': '/like', 'body': '{"target":"video"}', 'success': True,
                     'httpStatus': 200, 'requestedAt': 999, 'error': None}),
        7: ('confirmed_rating', {'previous_status': None, 'status': 'LIKE',
                                 'source': 'native', 'capture_id': None}),
        9: ('raw', []),
        10: ('raw', None),
        11: ('raw', False),
        12: ('raw', ''),
    }
    with conn:
        for identity, (kind, document) in events.items():
            conn.execute('INSERT INTO player_events(id,account_id,kind,video_id,payload,at,rating_action_id) '
                         'VALUES (?,1,?,\'video\',?,?,?)',
                         (identity, kind, json.dumps(document), 1000 + identity,
                          23 if kind == 'confirmed_rating' else None))
        seeds = [{'position': 0, 'recording_id': 2, 'unresolved_key': None, 'reason': None},
                 {'position': 2, 'recording_id': None, 'unresolved_key': 'pending', 'reason': 'unknown_recording'},
                 {'position': 3, 'recording_id': 1, 'unresolved_key': None, 'reason': None}]
        conn.execute("INSERT INTO player_events(id,kind,feedback_direction,payload,at) "
                     "VALUES (8,'recommendation_sound',1,?,1008)", (json.dumps(seeds),))
        for identity, sources in ((1, ['live', 'takeout']), (2, ['takeout']), (3, [])):
            conn.execute('INSERT INTO play_events(id,account_id,raw_identity_key,recording_id,played_at,day,sources) '
                         "VALUES (?,1,'first',1,?,'2026-12-01',?)", (identity, 100 + identity, json.dumps(sources)))
    return events, seeds


def test_populated_conversion_preserves_events_and_restart(event_database):
    conn, path = event_database
    events, seeds = populate(conn)
    history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
    migrate(conn, clock=lambda: 2000.)
    assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:len(history)] == history
    for identity, (kind, expected) in events.items():
        row = conn.execute('SELECT * FROM player_events WHERE id=?', (identity,)).fetchone()
        assert row['kind'] == kind and row['at'] == 1000 + identity
        assert player_event_fields.document(conn, row) == expected
        if identity >= 9:
            assert json.loads(player_event_fields.encode_document(conn, row)) == expected
    assert [tuple(row) for row in conn.execute('SELECT * FROM play_event_sources ORDER BY event_id,source')] == [
        (1, 'live'), (1, 'takeout'), (2, 'takeout')]
    assert [dict(row) for row in conn.execute('SELECT position,recording_id,unresolved_key,reason '
                                             'FROM player_event_seeds WHERE event_id=8 ORDER BY position')] == seeds
    assert tuple(conn.execute('SELECT id,previous_status,status,source FROM confirmed_rating_actions').fetchone()) == (
        23, None, 'LIKE', 'native')
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    reopened = Store(path)
    try:
        reopened.init_schema()
        listening_event_fields.validate(reopened.conn)
        assert reopened.player_events.event_for_capture(1, 1001, 'tick-one') == 1
        assert reopened.rec_signals.recent_mood_events()[0][2] == ['second', 'pending', 'first']
    finally:
        reopened.conn.close()


def test_failed_document_write_rolls_back_the_complete_conversion(event_database, monkeypatch):
    conn, _ = event_database
    populate(conn)
    history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
    original = Owner.write

    def fail(owner, connection, name, value):
        if owner == PLAYBACK and name == 'event:6':
            raise OSError('Interrupted event document')
        return original(owner, connection, name, value)

    with monkeypatch.context() as patch:
        patch.setattr(Owner, 'write', fail)
        with pytest.raises(OSError, match='Interrupted event document'):
            migrate(conn)
    assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version'))) == history
    assert 'payload' in {row[1] for row in conn.execute('PRAGMA table_info(player_events)')}
    assert conn.execute('SELECT type FROM sqlite_schema WHERE name=\'play_event_sources\'').fetchone()[0] == 'view'
    assert PLAYBACK.reference(conn, 'event:1') is None
    migrate(conn)
    assert PLAYBACK.read(conn, 'event:6')['httpStatus'] == 200


def test_sound_references_merge_in_original_order_and_protect_recordings(store):
    with store.conn.atomic():
        first = store.conn.execute("INSERT INTO recordings(identity_key) VALUES ('sound-first')").lastrowid
        second = store.conn.execute("INSERT INTO recordings(identity_key) VALUES ('sound-second')").lastrowid
        mood.record(store.conn, ['sound-second', 'pending', 'sound-first', 'sound-first'], 1, 100)
        with pytest.raises(sqlite3.IntegrityError):
            store.conn.execute('DELETE FROM recordings WHERE id=?', (first,))
        mood.resolve_key(store.conn, 'pending', second, None)
        mood.move_recording(store.conn, second, first)
        assert mood.recent(store.conn, 10) == [(100, 1, ['sound-first'])]
        assert not store.conn.execute('SELECT 1 FROM player_event_seeds WHERE recording_id=?', (second,)).fetchone()
        store.conn.execute('DELETE FROM player_events WHERE kind=\'recommendation_sound\'')
        assert not store.conn.execute('SELECT 1 FROM player_event_seeds').fetchone()


def test_empty_sound_feedback_remains_an_empty_list_in_event_inspection(store):
    with store.conn.atomic():
        mood.record(store.conn, [], 1, 100)
    event, = store.player_events.player_events_since(0)
    assert json.loads(event['payload']) == []


@pytest.mark.parametrize('value', [None, False, [], ''])
def test_new_raw_event_documents_preserve_false_values(store, value):
    account = store.accounts.upsert_account('main', None, True)
    store.player_events.record_player_event(account, 'raw', None, None, None, None, json.dumps(value), 1.)
    event, = store.player_events.player_events_since(0)
    assert json.loads(event['payload']) == value
