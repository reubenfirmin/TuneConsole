"""Radio seed retention and playback state."""
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.repos import track_sources


def test_repository_enforces_radio_seed_entry_retention_without_triggers(file_backed_store):
    store = file_backed_store
    with store.conn.atomic():
        rid = store.conn.execute("INSERT INTO recordings(identity_key) VALUES ('seed-rec')").lastrowid
        entry = store.conn.execute(
            "INSERT INTO track_sources(recording_id,video_id,source_type) VALUES (?,'seed-vid','youtube')",
            (rid,),
        ).lastrowid
    offer = {'menu_id': 'seeds', 'tracks': [{'video_id': 'seed-vid', 'recording_id': rid, 'key': 'seed-rec'}]}
    store.settings.set_setting('radio_seed_offer', json.dumps(offer))
    assert not store.conn.execute(
        "SELECT 1 FROM settings WHERE key IN ('radio_seed_offer','radio_seed_reference')"
    ).fetchone()

    with pytest.raises(sqlite3.IntegrityError, match='A saved Radio seed retains this entry'), store.conn.atomic():
        track_sources.delete(store.conn, entry)

    store.settings.delete_setting('radio_seed_offer')
    with store.conn.atomic():
        assert track_sources.delete(store.conn, entry) is True
