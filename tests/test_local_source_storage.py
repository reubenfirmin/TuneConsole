"""Registered source rows own local paths and survive installed-registry cutover."""
import json
from yt_playlist.core import sqlite as sqlite3
import wave
from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from yt_playlist.library.local_music import LocalMusic, file_revision
from yt_playlist.core.migrations import local_source_cutover
from yt_playlist.core.migrations.runner import Context
from yt_playlist.composition.store import Store
from yt_playlist.repos import local_sources
from yt_playlist.repos.local_sources import CONFIG_KEY
from yt_playlist.repos.state_document_files import LOCAL

REGISTRY_KEY = local_source_cutover.REGISTRY_KEY
from yt_playlist.web.app import create_app


def saved_sources(store):
    return [(row['id'], row['recording_id'], tuple(LOCAL.reference(store.conn, 'file:' + row['local_id'])))
            for row in store.conn.execute(
                "SELECT id,recording_id,local_id FROM track_sources WHERE source_type='local' ORDER BY id")]


def snapshot(folder):
    files = {}
    for index in range(2):
        path = folder / f'{index}.wav'
        with wave.open(str(path), 'wb') as audio:
            audio.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
            audio.writeframes(b'\x00\x01' * 8000)
        files[f'local-file-{index}'] = {
            'root': str(folder), 'file': path.name, 'revision': file_revision(path.stat()),
            'duration': 1, 'title': f'Song {index}', 'artist': 'Artist', 'album': 'Album',
            'tagged': True, 'audio_digest': str(index), 'artwork_stream': None,
        }
    return {'folders': {str(folder): {'identity': file_revision(folder.stat())[:2]}}, 'files': files}


def test_scan_refresh_during_publication_does_not_hide_new_files_from_identification(store, tmp_path, monkeypatch):
    local = LocalMusic(store, SimpleNamespace(accepting=False), lambda: False, now=lambda: 20)
    publish = store.tracks.publish_local_music
    original = snapshot(tmp_path)

    def refresh_before_commit(*args, **kwargs):
        with monkeypatch.context() as read:
            read.setattr(store.tracks, 'local_display_metadata', lambda: {})
            assert not local.snapshot['files']
        return publish(*args, **kwargs)

    monkeypatch.setattr(store.tracks, 'publish_local_music', refresh_before_commit)
    local._publish(original)
    assert local._published[0]['files'] == original['files']


def test_identification_preserves_concurrent_file_edit(store, tmp_path):
    original = snapshot(tmp_path)
    store.tracks.publish_local_music(original, 10)
    edited = deepcopy(original)
    edited['files']['local-file-0']['metadata'] = {'title': 'Listener edit'}
    store.tracks.publish_local_music(edited, 20, previous=original)
    pending = deepcopy(original)
    for row in pending['files'].values():
        row['review_token'] = 'checked'
    store.tracks.publish_local_music(pending, 30, previous=original)
    saved = store.tracks.load_local_music(30)['files']
    assert saved['local-file-0'] == edited['files']['local-file-0']
    assert saved['local-file-1']['review_token'] == 'checked'
    assert pending['files'] == saved


@pytest.mark.parametrize('cancel', [False, True])
def test_scan_retains_previous_files_until_last_publication(store, tmp_path, monkeypatch, cancel):
    from yt_playlist.core.local_source_policy import SCAN_CHECKPOINT

    original = snapshot(tmp_path)
    store.tracks.publish_local_music(original, 10)
    local = LocalMusic(store, SimpleNamespace(accepting=False), lambda: False, now=lambda: 20)
    monkeypatch.setattr(local, '_schedule_retry', lambda: None)
    sample = original['files']['local-file-0']
    files = {f'new-{i}': dict(sample, file=f'{i + 10}.wav', title=f'New {i}', audio_digest=f'digest{i}')
             for i in range(34)}
    saved_counts = []
    publish = store.tracks.publish_local_sources

    def capture(*args, **kwargs):
        publish(*args, **kwargs)
        saved = store.tracks.load_local_music(20)['files']
        saved_counts.append(len(saved))
        if not kwargs.get('finish_scan'):
            assert original['files'].keys() <= saved.keys()
            if cancel:
                local._scan_cancel.set()

    monkeypatch.setattr(store.tracks, 'publish_local_sources', capture)
    root = str(tmp_path)
    identity = original['folders'][root]['identity']
    local._finish_scan(dict(original, files=files, missing_files={}), root, identity, files, finish_scan=True)
    assert saved_counts == ([18] if cancel else [18, 34, 34])
    checkpoint = store.settings.get_setting(SCAN_CHECKPOINT)
    if cancel:
        assert local.last_failure == 'scan_cancelled'
        assert json.loads(checkpoint)['files'] == files
    else:
        assert not local.last_failure and not checkpoint
        assert local.snapshot['files'] == files


@pytest.mark.parametrize('interrupted', [False, True])
def test_startup_restores_missing_local_albums_without_republishing_sources(store, tmp_path, monkeypatch, interrupted):
    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
    saved = snapshot(tmp_path)
    saved['files']['local-file-0']['identification'] = {
        'verified': True, 'recording_id': '11111111-1111-4111-8111-111111111111',
        'title': 'Song 0', 'artist': 'Artist', 'release_details': [],
    }
    # Reproduce registered files from before startup album recovery: source
    # publication and confirmed identification already exist, albums do not.
    with monkeypatch.context() as setup:
        setup.setattr(local_sources, 'publish_albums', lambda *_, **_options: False)
        store.tracks.publish_local_music(saved, 10)
    sources = saved_sources(store)
    assert not store.conn.execute("SELECT 1 FROM album_provider_ids WHERE provider='local'").fetchone()
    if interrupted:
        publish = local_sources.publish_albums

        def fail_after_publication(*args):
            publish(*args)
            raise RuntimeError('Interrupted album publication')

        with monkeypatch.context() as failure:
            failure.setattr(local_sources, 'publish_albums', fail_after_publication)
            with pytest.raises(RuntimeError, match='Interrupted album publication'):
                create_app(store, dict, background_work=False)
        assert store.conn.execute('SELECT count(*) FROM albums').fetchone()[0] == 0
        assert store.conn.execute('SELECT count(*) FROM album_tracklists').fetchone()[0] == 0
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        albums = client.get('/albums')
        assert albums.status_code == 200
        album, = albums.context['albums']
        assert album['album'] == 'Album' and album['songs'] == 2
        assert app.state.local_music.snapshot['files']['local-file-0']['identification'] == \
            saved['files']['local-file-0']['identification']
    assert saved_sources(store) == sources


def test_source_row_authorizes_media_from_the_explicit_local_locator(store, tmp_path, monkeypatch):
    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
    saved = snapshot(tmp_path)
    store.tracks.publish_local_music(saved, 10)
    media = 'local-file-0'
    source = store.conn.execute('SELECT id,local_path,source_type,source_ref FROM track_sources WHERE local_id=?',
                                (media,)).fetchone()
    assert (source['local_path'], source['source_type'], source['source_ref']) == (
        str(tmp_path / '0.wav'), 'local', None)
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute('UPDATE track_sources SET source_ref=? WHERE id=?',
                           ('local-audio:' + media, source['id']))
    store.conn.commit()
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        response = client.get(f'/local-audio/{media}', headers={'Range': 'bytes=0-15'})
        assert response.status_code == 206
        assert response.content == (tmp_path / '0.wav').read_bytes()[:16]
        assert store.tracks.local_sources.local_playback_sources()[0]['local_id'] == media
        # Neither a stale settings record nor the process's in-memory catalog
        # grants access once its registered source has gone away.
        store.settings.set_setting(REGISTRY_KEY, json.dumps(saved))
        with store._lock:
            store.conn.execute('UPDATE track_sources SET local_id=? WHERE id=?', ('different-file-id', source['id']))
            store.conn.commit()
        # Inspect the retained in-memory value without refreshing it from SQL.
        # The public snapshot property deliberately observes source changes.
        assert media in app.state.local_music._published[0]['files']
        assert client.get(f'/local-audio/{media}').status_code == 404
        assert client.get(f'/local-artwork/{media}').status_code == 404


def test_offline_startup_preserves_sources_without_matching_the_catalog(store, tmp_path, monkeypatch):
    from yt_playlist.library import local_music

    saved = snapshot(tmp_path)
    saved['files']['local-file-0']['identification'] = {
        'verified': True, 'recording_id': '11111111-1111-4111-8111-111111111111',
        'title': 'Song 0', 'artist': 'Artist', 'release_details': [],
    }
    store.tracks.publish_local_music(saved, 10)
    sources = saved_sources(store)
    monkeypatch.setattr(local_music, '_folder_available', lambda *_: False)
    monkeypatch.setattr(store.tracks, 'associate_local_metadata',
                        lambda *_: pytest.fail('Availability-only startup matched the entire catalog'))
    monkeypatch.setattr(local_sources, 'musicbrainz_targets_for_sources',
                        lambda *_: pytest.fail('Availability-only startup resolved unchanged identities'))
    app = create_app(store, dict, background_work=False)
    assert not app.state.local_music.snapshot['folders'][str(tmp_path)]['available']
    assert not store.tracks.load_local_music(11)['folders'][str(tmp_path)]['available']
    assert saved_sources(store) == sources
    assert store.conn.execute(
        "SELECT count(*) FROM track_sources WHERE source_type='local' AND available=0").fetchone()[0] == 2
    monkeypatch.setattr(local_music, '_folder_available', lambda *_: True)
    assert app.state.local_music.registered_source('local-file-0') is not None
    assert app.state.local_music.snapshot['folders'][str(tmp_path)]['available']
    assert saved_sources(store) == sources
    assert store.conn.execute(
        "SELECT count(*) FROM track_sources WHERE source_type='local' AND available=1").fetchone()[0] == 2


def test_verified_local_metadata_publishes_year_without_guessing_album(store, tmp_path):
    saved = snapshot(tmp_path)
    reference = '11111111-1111-4111-8111-111111111111'
    row = saved['files']['local-file-0']
    row.update(tagged=False, album='', artist='', original_tags={}, identification={
        'verified': True, 'recording_id': reference, 'title': 'Song 0', 'artist': 'Artist',
        'year': '1999', 'release_details': [
            {'id': 'a', 'title': 'Original album', 'date': '1999'},
            {'id': 'b', 'title': 'Greatest hits', 'date': '2011'},
        ], 'release_references': ['a', 'b'],
    })
    store.tracks.publish_local_music(saved, 10)
    source = store.conn.execute('SELECT recording_id,album,mb_year FROM track_sources WHERE local_id=?',
                                ('local-file-0',)).fetchone()
    assert source['album'] is None and source['mb_year'] == '1999'
    assert LOCAL.read(store.conn, 'file:local-file-0')['details']['identification']['release_details'][1]['title'] == 'Greatest hits'
    assert store.conn.execute('SELECT effective_mb_year FROM track_sources WHERE local_id=?',
                              ('local-file-0',)).fetchone()[0] == '1999'

    # A deliberate file edit remains authoritative over provider metadata.
    changed = {**saved, 'files': {**saved['files'], 'local-file-0': {
        **row, 'metadata': {'year': '2001', 'album': 'My copy'}}}}
    store.tracks.publish_local_music(changed, 11, previous=saved)
    updated = store.conn.execute('SELECT album,mb_year FROM track_sources WHERE local_id=?',
                                 ('local-file-0',)).fetchone()
    assert (updated['album'], updated['mb_year']) == ('My copy', '2001')


def test_cutover_rolls_back_then_preserves_source_ids_and_intervening_edits(tmp_path, monkeypatch):
    path = str(tmp_path / 'cutover.db')
    store = Store(path)
    store.init_schema()
    saved = snapshot(tmp_path)
    store.tracks.publish_local_music(saved, 10)
    originals = list(store.conn.execute('SELECT id,recording_id,local_id FROM track_sources ORDER BY id'))
    # One row already has a newer edit; the other still needs conversion from
    # the installed settings registry. The newer row must win at cutover.
    edited = {**saved, 'files': {**saved['files'], 'local-file-0': {
        **saved['files']['local-file-0'], 'metadata': {'title': 'Changed before cutover'}}}}
    store.tracks.publish_local_music(edited, 11, previous=saved)
    _restore_local_album_guards(store)
    for name in (*local_source_cutover.source_locators.GUARDS,
                 *local_source_cutover.source_locators.ALBUM_GUARDS):
        sql = store.conn.execute("SELECT sql FROM sqlite_schema WHERE name=?", (name,)).fetchone()[0]
        store.conn.execute(f'DROP TRIGGER {name}')
        store.conn.execute(local_source_cutover.predecessor_trigger(sql, name))
    store.conn.execute('''UPDATE track_sources SET source_type=NULL,source_ref='local-audio:'||local_id,local_id=NULL,
        local_root=NULL,local_path=NULL,local_revision=NULL,local_details=NULL WHERE local_id='local-file-1' ''')
    store.conn.commit()
    store.settings.set_setting(CONFIG_KEY, None)
    store.settings.set_setting(REGISTRY_KEY, json.dumps(saved))
    original = local_source_cutover._stored_file
    def interrupted(*args, **kwargs):
        raise RuntimeError('interrupted conversion')
    monkeypatch.setattr(local_source_cutover, '_stored_file', interrupted)
    store.conn.execute('BEGIN IMMEDIATE')
    with pytest.raises(RuntimeError, match='interrupted conversion'):
        local_source_cutover.install(store.conn, Context(12))
    store.conn.rollback()
    monkeypatch.setattr(local_source_cutover, '_stored_file', original)
    store.conn.close()
    resumed = Store(path)
    assert resumed.conn.execute('SELECT 1 FROM settings WHERE key=?', (REGISTRY_KEY,)).fetchone() is not None
    resumed.conn.execute('BEGIN IMMEDIATE')
    local_source_cutover.install(resumed.conn, Context(14))
    local_source_cutover.validate(resumed.conn)
    from yt_playlist.core.migrations import local_state_files
    local_state_files.install(resumed.conn, None)
    for name in local_source_cutover.source_locators.ALBUM_GUARDS:
        resumed.conn.execute(f'DROP TRIGGER {name}')
    from yt_playlist.core.migrations import local_source_files, enrichment_results_and_musical_sources_cutover
    local_source_files.install(resumed.conn, None)
    enrichment_results_and_musical_sources_cutover._migrate_artwork_releases(resumed.conn)
    resumed.conn.commit()
    resumed.init_schema()
    assert [tuple(row) for row in resumed.conn.execute('SELECT id,recording_id,local_id FROM track_sources ORDER BY id')] == [
        tuple(row) for row in originals]
    assert resumed.conn.execute("SELECT COUNT(*) FROM track_sources WHERE source_type='local' AND source_ref IS NOT NULL").fetchone()[0] == 0
    with pytest.raises(sqlite3.IntegrityError, match='CHECK constraint failed'):
        resumed.conn.execute("UPDATE track_sources SET source_type=NULL WHERE local_id='local-file-0'")
    loaded = resumed.tracks.load_local_music(14)
    assert loaded['files']['local-file-0']['metadata']['title'] == 'Changed before cutover'
    config = json.loads(resumed.settings.get_setting(CONFIG_KEY))
    assert 'files' not in config and 'missing_files' not in config
    assert resumed.settings.get_setting(REGISTRY_KEY) is None
    resumed.settings.set_setting(REGISTRY_KEY, json.dumps({'files': {'stale': {'file': '/etc/passwd'}}}))
    assert resumed.tracks.load_local_music(15) == loaded
    resumed.conn.close()


@pytest.mark.parametrize('verified', [False, True])
def test_cutover_publishes_registry_only_files_with_artist_credits(tmp_path, verified):
    store = Store(str(tmp_path / 'registry-only.db'))
    store.init_schema()
    _restore_local_album_guards(store)
    saved = snapshot(tmp_path)
    if verified:
        saved['files']['local-file-0']['identification'] = {
            'verified': True, 'recording_id': '11111111-1111-4111-8111-111111111111',
            'title': 'Verified song', 'artist': 'Artist', 'release_references': ['release-one', 'release-two'],
        }
    for name in (*local_source_cutover.source_locators.GUARDS,
                 *local_source_cutover.source_locators.ALBUM_GUARDS):
        sql = store.conn.execute("SELECT sql FROM sqlite_schema WHERE name=?", (name,)).fetchone()[0]
        store.conn.execute(f'DROP TRIGGER {name}')
        store.conn.execute(local_source_cutover.predecessor_trigger(sql, name))
    store.conn.commit()
    store.settings.set_setting(REGISTRY_KEY, json.dumps(saved))
    store.conn.execute('BEGIN IMMEDIATE')
    local_source_cutover.install(store.conn, Context(14))
    local_source_cutover.validate(store.conn)
    from yt_playlist.core.migrations import local_state_files
    local_state_files.install(store.conn, None)
    for name in local_source_cutover.source_locators.ALBUM_GUARDS:
        store.conn.execute(f'DROP TRIGGER {name}')
    from yt_playlist.core.migrations import local_source_files, enrichment_results_and_musical_sources_cutover
    local_source_files.install(store.conn, None)
    enrichment_results_and_musical_sources_cutover._migrate_artwork_releases(store.conn)
    store.conn.commit()
    store.init_schema()
    sources = store.conn.execute("SELECT id,local_id FROM track_sources WHERE source_type='local' ORDER BY local_id").fetchall()
    assert [row['local_id'] for row in sources] == ['local-file-0', 'local-file-1']
    assert {row['entry_id'] for row in store.conn.execute('SELECT entry_id FROM entry_artists')} == {
        row['id'] for row in sources}
    assert store.conn.execute("SELECT COUNT(*) FROM album_provider_ids WHERE provider='local'").fetchone()[0] == 1
    assert store.tracks.load_local_music(15)['files'] == saved['files']
    if verified:
        source = store.conn.execute("SELECT * FROM track_sources WHERE local_id='local-file-0'").fetchone()
        assert source['title'] == 'Verified song'
        assert source['artwork_status'] == 'retry'
        releases = [
            row[0]
            for row in store.conn.execute(
                'SELECT release_id FROM track_source_artwork_releases WHERE entry_id=? ORDER BY position',
                (source['id'],),
            )
        ]
        assert releases == ['release-one', 'release-two']
        assert store.conn.execute('SELECT mb_recording_id FROM recordings WHERE id=?',
                                  (source['recording_id'],)).fetchone()[0] == '11111111-1111-4111-8111-111111111111'
    assert store.settings.get_setting(REGISTRY_KEY) is None
    store.conn.close()


def _restore_local_album_guards(store):
    from yt_playlist.core.migrations import remove_album_publication_guards, local_source_files
    from yt_playlist.core.migrations.drop_dead_schema_columns import _rewrite_table_sql
    with store.conn.atomic():
        store.conn.execute('DROP TABLE track_source_artwork_releases')
        store.conn.execute('ALTER TABLE track_sources ADD COLUMN artwork_release_ids TEXT')
        _rewrite_table_sql(store.conn, 'track_sources', ((', ' + local_source_files.LOCATOR, ''),))
        for column in local_source_files.OLD_COLUMNS:
            store.conn.execute('ALTER TABLE track_sources ADD COLUMN ' + column)
        for row in store.conn.execute("SELECT local_id FROM track_sources WHERE source_type='local'").fetchall():
            document = LOCAL.read(store.conn, 'file:' + row['local_id'])
            store.conn.execute('UPDATE track_sources SET local_revision=?,local_details=? WHERE local_id=?',
                (json.dumps(document['revision']), json.dumps(document['details']), row['local_id']))
        for sql in local_source_files.predecessor(()):
            store.conn.execute(sql)
        for sql in remove_album_publication_guards.predecessor(()):
            if sql.split()[2] in local_source_cutover.source_locators.ALBUM_GUARDS:
                store.conn.execute(sql)


def test_edit_writes_only_the_changed_source_details(store, tmp_path):
    saved = snapshot(tmp_path)
    saved['files']['local-file-1'].update(artist='Other artist', album='Other album')
    store.tracks.publish_local_music(saved, 10)
    music = create_app(store, dict, background_work=False).state.local_music
    before = music.catalog
    statements = []
    store.conn.set_trace_callback(statements.append)
    try:
        assert music.edit_metadata('local-file-0', {'title': 'Changed'})
    finally:
        store.conn.set_trace_callback(None)
    writes = {statement for statement in statements
              if statement.startswith('INSERT INTO collection_file_writes') and 'file:local-file-' in statement}
    assert len(writes) == 1
    assert all('local-file-1' not in statement for statement in writes)
    assert store.settings.get_setting(REGISTRY_KEY) is None
    assert music.catalog['tracks']['local-file-0']['title'] == 'Changed'
    assert music.catalog['tracks']['local-file-1'] is before['tracks']['local-file-1']
    untouched_artist = next(key for key, artist in before['artists'].items() if artist['artist'] == 'Other artist')
    assert music.catalog['artists'][untouched_artist] is before['artists'][untouched_artist]


def test_album_occurrence_uses_the_explicit_local_source_kind(store, tmp_path):
    from yt_playlist.repos import album_tracklists

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    source = store.conn.execute("SELECT id FROM track_sources WHERE source_type='local' ORDER BY id").fetchone()[0]
    store.collection.add_saved_album({'browse': 'controlled-release', 'title': 'Album', 'artist': 'Artist'})
    album = store.collection.album_id('controlled-release')
    with store.conn:
        publication = album_tracklists.begin(store.conn, album, 'controlled-release')
        occurrence = album_tracklists.occurrence(store.conn, publication, entry_id=source, position=0)
        assert store.conn.execute('SELECT provider FROM album_occurrence_sources WHERE occurrence_id=?',
                                  (occurrence,)).fetchone()[0] == 'local'
        recording = store.conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (source,)).fetchone()[0]
        with pytest.raises(ValueError, match='source disagrees'):
            album_tracklists.occurrence(store.conn, publication, entry_id=source, recording_id=recording+999, position=1)


def test_upgrade_restores_only_missing_local_preferences(store):
    from yt_playlist.core.migrations import local_album_primary

    for name in ('broken', 'intact'):
        store.collection.add_saved_album({'browse': name, 'title': name, 'artist': 'Artist'})
    with store.conn.atomic():
        for name in ('broken', 'intact'):
            album = store.collection.album_id(name)
            for suffix in ('z', 'a'):
                store.conn.execute(
                    "INSERT INTO album_provider_ids(provider,provider_id,album_id,is_primary,equivalence_digest,verified_at) "
                    "VALUES ('local',?,?,?,'proof',1)", (name + suffix, album, int(name == 'intact' and suffix == 'z')))
        local_album_primary.install(store.conn, None)
    preferred = store.conn.execute("SELECT provider_id FROM album_provider_ids WHERE is_primary=1")
    assert {row[0] for row in preferred} == {'broken', 'intact', 'brokena', 'intactz'}


@pytest.mark.parametrize('existing_local', [False, True])
def test_publish_albums_reassociates_local_album_without_merging_shared_or_youtube_albums(store, tmp_path, existing_local):
    from yt_playlist.repos import album_tracklists

    saved = snapshot(tmp_path)
    store.tracks.publish_local_music(saved, 10)
    local_key, prev_album = store.conn.execute(
        "SELECT provider_id, album_id FROM album_provider_ids WHERE provider='local'").fetchone()
    assert store.conn.execute(
        "SELECT COUNT(*) FROM album_tracklists WHERE album_id=? AND provider='local' AND provider_id=?",
        (prev_album, local_key)).fetchone()[0] == 1

    # Case 1: prev_album also owns another local provider representation; moving local_key
    # onto a matched YouTube album must move only local_key's tracklist without retiring prev_album.
    extra_id = store.tracks.upsert_track('extra-vid', 'Extra', 'Artist', duration_s=180, available=True)
    with store.conn:
        store.conn.execute(
            "INSERT INTO album_provider_ids(provider,provider_id,album_id,is_primary,equivalence_digest,verified_at) "
            "VALUES ('local','other-local',?,0,'proof-1',10)",
            (prev_album,))
        extra_tl = album_tracklists.begin(store.conn, prev_album, 'other-local', provider='local', expected_count=1, fetched_at=10)
        album_tracklists.occurrence(store.conn, extra_tl, entry_id=extra_id, position=0)
        album_tracklists.finish(store.conn, extra_tl, complete=True)

    local_entries = [row[0] for row in store.conn.execute(
        "SELECT id FROM track_sources WHERE source_type='local' ORDER BY local_id")]
    store.collection.add_saved_album({'browse': 'yt-album-1', 'title': 'Album', 'artist': 'Artist'})
    yt_album_1 = store.collection.album_id('yt-album-1')
    with store.conn:
        if existing_local:
            store.conn.execute(
                "INSERT INTO album_provider_ids(provider,provider_id,album_id,is_primary) "
                "VALUES ('local','preferred-local',?,1)", (yt_album_1,))
        yt_tl_1 = album_tracklists.begin(store.conn, yt_album_1, 'yt-album-1', provider='youtube',
                                         expected_count=len(local_entries), fetched_at=10)
        for pos, entry_id in enumerate(local_entries):
            album_tracklists.occurrence(store.conn, yt_tl_1, entry_id=entry_id, position=pos)
        album_tracklists.finish(store.conn, yt_tl_1, complete=True)

    with store.conn:
        local_sources.publish_albums(store.conn, saved, 11)
    assert store.conn.execute(
        "SELECT album_id FROM album_provider_ids WHERE provider='local' AND provider_id=?",
        (local_key,)).fetchone()[0] == yt_album_1
    assert store.conn.execute(
        'SELECT canonical_album_id FROM albums WHERE id=?', (prev_album,)).fetchone()[0] is None
    assert store.conn.execute(
        "SELECT album_id FROM album_tracklists WHERE provider='local' AND provider_id=?",
        (local_key,)).fetchone()[0] == yt_album_1
    assert store.conn.execute(
        "SELECT album_id FROM album_tracklists WHERE provider='local' AND provider_id='other-local'").fetchone()[0] == prev_album
    assert store.conn.execute(
        "SELECT provider_id FROM album_provider_ids WHERE album_id=? AND provider='local' AND is_primary=1",
        (prev_album,)).fetchone()[0] == 'other-local'
    assert store.conn.execute(
        "SELECT provider_id FROM album_provider_ids WHERE album_id=? AND provider='local' AND is_primary=1",
        (yt_album_1,)).fetchone()[0] == ('preferred-local' if existing_local else local_key)

    # Case 2: local_key is already linked to yt_album_1 and now matches yt_album_2;
    # re-associating local_key must not merge or retire yt_album_1.
    store.collection.add_saved_album({'browse': 'yt-album-2', 'title': 'Album Alt', 'artist': 'Artist'})
    yt_album_2 = store.collection.album_id('yt-album-2')
    with store.conn:
        yt_tl_2 = album_tracklists.begin(store.conn, yt_album_2, 'yt-album-2', provider='youtube',
                                         expected_count=len(local_entries), fetched_at=12)
        for pos, entry_id in enumerate(local_entries):
            album_tracklists.occurrence(store.conn, yt_tl_2, entry_id=entry_id, position=pos)
        album_tracklists.finish(store.conn, yt_tl_2, complete=True)
    saved_alt = snapshot(tmp_path)
    for row in saved_alt['files'].values():
        row['album'] = 'Album Alt'
    store.tracks.publish_local_music(saved_alt, 12)
    assert store.conn.execute('SELECT canonical_album_id FROM albums WHERE id=?', (yt_album_1,)).fetchone()[0] is None
    assert store.conn.execute(
        "SELECT album_id FROM album_tracklists WHERE provider='youtube' AND provider_id='yt-album-1'").fetchone()[0] == yt_album_1

    # Case 3: album_tracklists.merge self-heals a tracklist whose provider_id already points elsewhere.
    with store.conn:
        store.conn.execute(
            "UPDATE album_provider_ids SET album_id=?,is_primary=0,equivalence_digest='proof-2',verified_at=13 "
            "WHERE provider='local' AND provider_id='other-local'",
            (yt_album_2,))
        album_tracklists.merge(store.conn, yt_album_1, prev_album)
    assert store.conn.execute(
        "SELECT album_id FROM album_tracklists WHERE provider='local' AND provider_id='other-local'").fetchone()[0] == yt_album_2
