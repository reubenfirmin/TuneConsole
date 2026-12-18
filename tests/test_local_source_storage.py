"""Registered source rows own local paths and survive installed-registry cutover."""
import json
from yt_playlist.core import sqlite as sqlite3
from yt_playlist.core.db_revisions import Revisions
import wave
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from yt_playlist.library.local_music import LocalMusic, file_revision
from yt_playlist.repos import local_sources
from yt_playlist.repos.state_document_files import LOCAL

REGISTRY_KEY = 'local_music_preview'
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
            'tagged': True, 'artwork_stream': None,
        }
    return {'folders': {str(folder): {'identity': file_revision(folder.stat())[:2]}}, 'files': files}


@pytest.fixture
def released_local_store(tmp_path):
    from yt_playlist.composition.store import Store
    from yt_playlist.core.migrations import schema_bootstrap

    store = Store(tmp_path / 'released.db')
    try:
        with store.conn.atomic():
            schema_bootstrap.install_release(store.conn, 1.)
        store._bind_repositories()
        store._snapshot_revisions = Revisions(store.conn)
        yield store
    finally:
        store.conn.close()


@pytest.mark.parametrize('missing', [False, True])
def test_upgrade_separates_copies_and_preserves_source_choices(released_local_store, tmp_path, missing):
    from yt_playlist.core.local_source_policy import file_origin

    store = released_local_store
    original = snapshot(tmp_path)
    origin = file_origin(json.dumps(['shared', None, 1]))
    for row in original['files'].values():
        row.update(recording_origin=origin, audio_digest='shared')
    store.tracks.publish_local_music(original, 10)
    first, second = saved_sources(store)
    assert first[1] == second[1]
    playlist = store.playlists.create_device_playlist('Local', [(a, b, origin) for a, b, _ in (first, second)])
    capture = str(uuid4())
    assert store.history.repository.record_local_listen('local-file-1', capture, origin, 1, False, True, 15, 'UTC')
    if missing:
        original['missing_files'] = {'local-file-1': original['files'].pop('local-file-1')}
        store.tracks.publish_local_music(original, 16)
    Revisions.unbind(store.conn)
    with store.conn.atomic():
        for identity in ('local-file-0', 'local-file-1'):
            name = 'file:' + identity
            document = LOCAL.read(store.conn, name)
            del document['details']['recording_origin']
            LOCAL.write(store.conn, name, document)
        store.conn.execute("INSERT INTO item_ratings(recording_id,recording_reference,status,source,observed_at) "
                           "VALUES (?,?,'LIKE','api',20)", (first[1], origin))
    store.init_schema()
    updated = store.tracks.load_local_music(30)
    assert all('audio_digest' not in row for group in ('files', 'missing_files') for row in updated[group].values())
    left, right = saved_sources(store)
    assert left[:2] == first[:2] and right[0] == second[0] and right[1] != left[1]
    assert store.history.repository.local_listen_event(capture)['recording_id'] == right[1]
    assert list(map(tuple, store.conn.execute(
        'SELECT track_source_id,recording_id FROM playlist_items WHERE playlist_id=? ORDER BY position',
        (playlist,)))) == [left[:2], right[:2]]
    assert {row[0] for row in store.conn.execute("SELECT recording_id FROM item_ratings WHERE status='LIKE'")} == {
        left[1], right[1]}
    updated['files'].update(updated.pop('missing_files'))
    store.tracks.publish_local_music(updated, 40)
    assert saved_sources(store) == [left, right]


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


@pytest.mark.parametrize('collision', ['before_publish', 'during_publish', 'other_file', 'replacement'])
def test_local_edit_overlapping_identification(store, tmp_path, monkeypatch, collision):
    original = snapshot(tmp_path)
    identity = 'local-file-0'
    row = original['files'][identity]
    reference = '11111111-1111-4111-8111-111111111111'
    row['identification'] = dict(verified=True, recording_id=reference, title=row['title'],
                                 artist=row['artist'], release_details=[])
    store.tracks.publish_local_music(original, 10)
    app = create_app(store, dict, background_work=False)
    music = app.state.local_music
    edit = dict(title='Renamed', artist='Other artist', album='Other release')
    refreshed = dict(row['identification'], year='1999')
    endpoint = '/songs/metadata'
    with TestClient(app, base_url='http://localhost') as client:
        # Complete the worker's independent read after the form has been
        # submitted but before the metadata write reaches storage.
        before = music.snapshot
        owner, method = ((music, '_publish') if collision in ('before_publish', 'other_file')
                         else (music.store.tracks, 'publish_local_music'))
        publish = getattr(owner, method)
        calls = []

        def finish_identification(pending, *args, **kwargs):
            if not calls and pending['files'][identity].get('metadata') == edit:
                calls.append(identity)
                if collision == 'replacement':
                    replaced = deepcopy(before)
                    replaced['files'][identity]['revision'][-1] += 1
                    music._publish(replaced, previous_files=before)
                elif collision == 'other_file':
                    music._apply_identification(
                        {'local-file-1': (before['files']['local-file-1'], {'identity_evidence': {'reason': 'no_match'}})},
                        music._identity_epoch)
                else:
                    music._apply_identification(
                        {identity: (before['files'][identity], {'identification': refreshed})},
                        music._identity_epoch)
            return publish(pending, *args, **kwargs)

        monkeypatch.setattr(owner, method, finish_identification)
        result = client.post(endpoint, json={'song': {'local_id': identity}, **edit})
        assert calls == [identity]
        saved = store.tracks.load_local_music(20)['files'][identity]
        if collision == 'replacement':
            assert result.status_code != 200
            assert not saved.get('metadata')
            assert music.catalog['tracks'][identity]['entry']['title'] == row['title']
            return
        assert result.status_code == 200
        current = client.get(endpoint, params={'local_id': identity}).json()['metadata']
        assert {key: current[key] for key in edit} == edit
        if collision == 'other_file':
            other = store.tracks.load_local_music(20)['files']['local-file-1']
            assert other['identity_evidence']['reason'] == 'no_match'
            assert music.snapshot['files']['local-file-1'] == other
        else:
            assert saved['identification'] == refreshed
        assert saved['metadata'] == edit
        assert music.snapshot['files'][identity] == saved
        assert music.catalog['tracks'][identity]['entry']['title'] == edit['title']
    reopened = create_app(store, dict, background_work=False).state.local_music
    assert reopened.snapshot['files'][identity] == saved
    assert reopened.metadata(identity)['orig_title'] == row['title']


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
    files = {f'new-{i}': dict(sample, file=f'{i + 10}.wav', title=f'New {i}')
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
