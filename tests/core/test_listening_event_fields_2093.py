"""Listening events preserve payloads and recording references."""
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.repos import mood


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
