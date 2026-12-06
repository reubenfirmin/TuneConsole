"""Ordinary saved Radio choices retain offered-menu identity across restart."""
import json

import pytest

from yt_playlist.core.store import Store
from yt_playlist.repos import radio_storage
from yt_playlist.web.radio_persistence import RadioPersistence


def seed(store):
    source = store.tracks.upsert_track('choice-song', 'Choice song', 'Artist')
    rid = store.tracks.recording_for_source('choice-song')
    local_id = store.playlists.create_device_playlist('Radio', [(source, rid, None, None, None)], generated=True)
    track = store.radio_catalog.details(['choice-song'])['choice-song']
    state = {'version': 2, 'episode_id': 'episode', 'identity': None, 'app_owned': True,
        'phase': 'playing', 'playlist': None, 'local_id': local_id, 'title': 'Radio',
        'tracks': [track], 'position': 0, 'heard': [track], 'choices': {},
        'selected_occurrence_id': 'saved-occurrence'}
    store.radio_checkpoints.save(json.dumps(state), expected=None)
    return store.radio_checkpoints.load()[0]


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    """Checkpoint persistence does not construct an HTTP application."""


def test_page_snapshot_does_not_adopt_a_newer_checkpoint_write_token(file_backed_store):
    store = file_backed_store
    state = seed(store)
    persistence = RadioPersistence(store.radio_checkpoints)
    original_token = persistence.revision
    newer = {**state, 'choices': {'choice-song': {'id': 'new-choice', 'menu_id': 'new-menu'}}}
    next_token = store.radio_checkpoints.save(json.dumps(newer), expected=original_token)
    with store.read_view() as reader:
        assert persistence.view(reader) == {**newer, 'halted': False, 'stopped': False}
    assert persistence.revision == original_token
    with pytest.raises(ValueError, match='changed.*worker'):
        persistence._write(json.dumps({**state, 'choices': {'choice-song': 'stale'}}))
    assert radio_storage.load(store.conn) == (newer, next_token)


def test_choice_and_menu_survive_checkpoint_publication_and_restart(file_backed_store):
    store = file_backed_store
    state = seed(store)
    for choice in ({'id': 'branch', 'menu_id': 'offered-menu'}, 'historical-choice', None):
        state['choices'] = {'choice-song': choice}
        token = store.radio_checkpoints.load()[1]
        store.radio_checkpoints.save(json.dumps(state), expected=token)
        assert radio_storage.load_published(store.conn)[0] == state
        reopened = Store(store._db_path)
        try:
            reopened.init_schema()
            assert radio_storage.load(reopened.conn)[0] == state
            assert not reopened.conn.execute('PRAGMA foreign_key_check').fetchone()
        finally:
            reopened.conn.close()
    columns = {row[1] for row in store.conn.execute('PRAGMA table_info(radio_sessions)')}
    assert not {'operation_json', 'seeded_recovery', 'policy_roots'} & columns
