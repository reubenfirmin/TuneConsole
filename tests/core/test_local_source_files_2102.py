"""Whole local-file facts survive cutover, rollback and pinned readers."""
from contextlib import closing
from copy import deepcopy
import json
import shutil
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.test_local_source_storage import snapshot
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular, schema_bootstrap, local_source_files, local_source_cutover
from yt_playlist.repos import local_document_state, track_sources
from yt_playlist.repos.state_document_files import LOCAL, Owner


@pytest.fixture(scope='module')
def local_predecessor(tmp_path_factory):
    path = tmp_path_factory.mktemp('local-predecessor') / 'state.db'
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            conn.execute('BEGIN')
            schema_bootstrap.install_release(conn, 1.)
        boundary = next(i for i, change in enumerate(regular.CHANGES) if change.name == local_source_files.NAME)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn)
    return path


@pytest.fixture
def installed_files(tmp_path, local_predecessor):
    path = tmp_path / 'state.db'
    shutil.copyfile(local_predecessor, path)
    saved = snapshot(tmp_path)
    saved['files']['local-file-0'].update(
        title='Björk', original_tags={'stream': {'TITLE': 'Björk'}, 'container': {}},
        identification={'verified': True, 'release_details': [{'title': 'First'}, {'title': 'First'}]},
        rejected_recordings=['second', 'first'], identity_review={'source_association': None})
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            recording = conn.execute("INSERT INTO recordings(identity_key,title,artist) VALUES ('local-test','Song','Artist')").lastrowid
            for position, (identity, row) in enumerate(saved['files'].items()):
                conn.execute('INSERT INTO track_sources(recording_id,source_type,local_id,local_root,local_path,'
                    'local_revision,local_details,local_present,title,artist) VALUES (?,\'local\',?,?,?,?,?,?,?,?)',
                    (recording, identity, row['root'], str(tmp_path / row['file']), json.dumps(row['revision']),
                     json.dumps({k: v for k, v in row.items() if k not in ('root', 'file', 'revision')}),
                     int(position == 0), row['title'], row['artist']))
    return path, saved


def test_populated_cutover_restart_and_no_json_columns(installed_files):
    path, saved = installed_files
    store = Store(path)
    try:
        history = list(map(tuple, store.conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        before = list(map(tuple, store.conn.execute(
            'SELECT id,recording_id,local_id,local_root,local_path,local_present FROM track_sources ORDER BY id')))
        triggers = store.conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        boundary = next(i for i, change in enumerate(regular.CHANGES) if change.name == local_source_files.NAME)
        with pytest.MonkeyPatch.context() as target:
            target.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])
            store.init_schema()
        assert list(map(tuple, store.conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:len(history)] == history
        assert list(map(tuple, store.conn.execute(
            'SELECT id,recording_id,local_id,local_root,local_path,local_present FROM track_sources ORDER BY id'))) == before
        assert store.conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == triggers - 2
    finally:
        store.conn.close()
    reopened = Store(path)
    try:
        reopened.init_schema()
        loaded = reopened.tracks.load_local_music(12)
        assert loaded['files'] == {'local-file-0': saved['files']['local-file-0']}
        assert loaded['missing_files'] == {'local-file-1': saved['files']['local-file-1']}
        local_source_files.validate(reopened.conn)
        assert not reopened.conn.execute('PRAGMA foreign_key_check').fetchall()
    finally:
        reopened.conn.close()


def test_failed_file_publication_rolls_back_the_migration(installed_files, monkeypatch):
    path, _ = installed_files
    store = Store(path)
    original = Owner.write

    def fail(owner, conn, identity, document):
        if owner == LOCAL and identity == 'file:local-file-1':
            raise OSError('Interrupted local source publication')
        return original(owner, conn, identity, document)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(Owner, 'write', fail)
            with pytest.raises(OSError, match='Interrupted local source'):
                store.init_schema()
        store = Store(path)
        assert store.conn.execute("SELECT max(version) FROM schema_changes").fetchone()[0] == 360
        assert 'local_details' in {r[1] for r in store.conn.execute('PRAGMA table_info(track_sources)')}
        assert LOCAL.reference(store.conn, 'file:local-file-0') is None
        assert store.conn.execute('SELECT count(*) FROM track_sources WHERE local_details IS NOT NULL').fetchone()[0] == 2
        store.init_schema()
        assert LOCAL.read(store.conn, 'file:local-file-1') is not None
    finally:
        store.conn.close()


@pytest.mark.parametrize('verified', [False, True])
def test_registry_only_files_upgrade_from_their_actual_historical_schema(tmp_path, verified):
    path = tmp_path / 'registry-predecessor.db'
    saved = snapshot(tmp_path)
    saved['missing_files'] = {'local-file-1': saved['files'].pop('local-file-1')}
    if verified:
        saved['files']['local-file-0']['identification'] = {
            'verified': True, 'recording_id': '11111111-1111-4111-8111-111111111111',
            'title': 'Verified song', 'artist': 'Artist', 'release_references': ['release-one', 'release-two'],
        }
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            conn.execute('BEGIN')
            schema_bootstrap.install_release(conn, 1.)
        boundary = next(i for i, change in enumerate(regular.CHANGES) if change.name == local_source_cutover.NAME)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn)
        with conn:
            conn.execute('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)',
                         (local_source_cutover.REGISTRY_KEY, json.dumps(saved)))
    store = Store(path)
    try:
        store.init_schema()
        assert store.tracks.load_local_music(15)['files'] == saved['files']
        assert store.tracks.load_local_music(15)['missing_files'] == saved['missing_files']
        assert tuple(store.conn.execute("SELECT local_present,available FROM track_sources WHERE local_id='local-file-1'").fetchone()) == (0, 0)
        assert store.conn.execute("SELECT count(*) FROM track_sources WHERE source_type='local'").fetchone()[0] == 2
        assert store.conn.execute("SELECT count(DISTINCT entry_id) FROM entry_artists").fetchone()[0] == 2
        assert store.conn.execute("SELECT count(*) FROM album_provider_ids WHERE provider='local'").fetchone()[0] == 1
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
    finally:
        store.conn.close()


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
