"""Local file facts and receipts stay consistent across writes and pinned reads."""
from copy import deepcopy
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.test_local_source_storage import snapshot
from yt_playlist.composition.store import Store
from yt_playlist.repos import local_document_state, track_sources
from yt_playlist.repos.state_document_files import LOCAL


@pytest.mark.parametrize('change', ['details', 'revision'])
def test_saved_comparison_rejects_only_changed_file_facts(store, tmp_path, change):
    saved = snapshot(tmp_path)
    store.tracks.upsert_track('other', 'Different song', 'Other artist', 'Different album', 100)
    store.tracks.publish_local_sources(saved, 10)
    rows = store.tracks.local_sources.local_youtube_metadata_sources()
    local = next(row for row in rows if row['local_id'] == 'local-file-0')
    youtube = next(row for row in rows if row['video_id'] == 'other')
    assert store.tracks.local_sources.match_still_current(youtube, local)
    edited = deepcopy(saved)
    if change == 'details':
        edited['files']['local-file-0']['review_token'] = 'new decision'
    else:
        edited['files']['local-file-0']['revision'][-1] += 1
    store.tracks.publish_local_sources(edited, 11, previous=saved)
    assert not store.tracks.local_sources.match_still_current(youtube, local)


def test_reader_keeps_old_file_facts_and_delete_releases_receipt(tmp_path):
    path = tmp_path / 'state.db'
    store = Store(path)
    store.init_schema()
    saved = snapshot(tmp_path)
    try:
        store.tracks.publish_local_sources(saved, 10)
        with store.read_view(pinned=True) as reader:
            before = reader.tracks.load_local_music(10)
            changed = deepcopy(saved)
            changed['files']['local-file-0']['metadata'] = {'title': 'Listener edit'}
            store.tracks.publish_local_sources(changed, 11, previous=saved)
            assert reader.tracks.load_local_music(11) == before
        assert store.tracks.load_local_music(11)['files'] == changed['files']
        with store.conn.atomic():
            recording = store.conn.execute("INSERT INTO recordings(identity_key,title,artist) VALUES ('disposable','T','A')").lastrowid
            entry = track_sources.create(store.conn, recording, None, None, 'T', 'A', local={
                'local_id': 'disposable', 'local_root': str(tmp_path), 'local_path': str(tmp_path / 'x.wav'),
                'local_present': 1, 'local_file': {'revision': [1, 2, 3, 4, 5], 'details': {}}})
            assert LOCAL.reference(store.conn, 'file:disposable')
            assert track_sources.delete(store.conn, entry)
            assert LOCAL.reference(store.conn, 'file:disposable') is None
    finally:
        store.conn.close()


def test_selected_receipt_keeps_source_body_and_digest_together(store, tmp_path):
    saved = snapshot(tmp_path)
    store.tracks.publish_local_sources(saved, 10)
    source = store.conn.execute(f'SELECT s.*,{local_document_state.FILE_COLUMNS} '
        f'FROM track_sources s {local_document_state.FILE_JOIN} '
        "WHERE s.local_id='local-file-0'").fetchone()
    changed = deepcopy(saved)
    changed['files']['local-file-0']['metadata'] = {'title': 'New title'}
    store.tracks.publish_local_sources(changed, 11, previous=saved)
    facts = local_document_state.file_facts(store.conn, source)
    assert facts['local_file']['details'] == {key: value for key, value in saved['files']['local-file-0'].items()
        if key not in ('root', 'file', 'revision')}
    assert facts['local_file_digest'] == source['local_file_digest']
    assert facts['local_file_digest'] != LOCAL.reference(store.conn, 'file:local-file-0')[1]


@pytest.mark.parametrize('values', [
    {'source_type': None}, {'local_id': ''}, {'local_root': None}, {'local_path': ''}, {'video_id': 'youtube'},
])
def test_native_locator_constraint_rejects_invalid_local_sources(store, tmp_path, values):
    store.tracks.publish_local_sources(snapshot(tmp_path), 10)
    with pytest.raises(sqlite3.IntegrityError, match='CHECK constraint failed'):
        with store.conn.atomic():
            store.conn.execute('UPDATE track_sources SET ' + ','.join(name + '=?' for name in values) +
                " WHERE local_id='local-file-0'", tuple(values.values()))
