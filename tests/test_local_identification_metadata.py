"""MusicBrainz facts survive identification and reach ordinary catalog metadata."""
import json
from contextlib import closing
from urllib.error import HTTPError

import pytest

from yt_playlist.library import local_music
from yt_playlist.composition.store import Store
from yt_playlist.core.activity import Activity
from yt_playlist.providers import musicbrainz
from yt_playlist.repos import metadata_writes
from yt_playlist.integrations.base import IntegrationUnavailable


REFERENCE = '11111111-1111-4111-8111-111111111111'


@pytest.fixture(params=('consumer', 'runtime'))
def store(store, request, tmp_path):
    if request.param == 'consumer':
        yield store
    else:
        current = Store(str(tmp_path / 'current.db'))
        with closing(current.conn):
            current.init_schema()
            yield current


@pytest.fixture
def registered(store, tmp_path, monkeypatch):
    path = tmp_path / 'untagged.mp3'
    path.write_bytes(b'controlled local audio identification')
    row = {'root': str(tmp_path), 'file': path.name, 'revision': local_music.file_revision(path.stat()),
           'title': path.stem, 'artist': '', 'duration': 180, 'tagged': False}
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True}},
                                    'files': {'local-file': row}}, 1)
    work = Activity()
    work.close_admission()
    music = local_music.LocalMusic(store, work, lambda: False, now=lambda: 100,
                                  youtube=lambda: pytest.fail('No YouTube audio acquisition'))
    monkeypatch.setattr(music, '_schedule_retry', lambda: None)
    monkeypatch.setattr(music, '_identify_audio', lambda *_args: {
        'reason': 'metadata_pending', 'candidates': [
            {'recording_id': REFERENCE, 'score': .99, 'acoustid_id': 'acoustic', 'confirmable': True}]})
    return music, row


def details(releases=(), **extra):
    return {'id': REFERENCE, 'title': 'Identified Song', 'artist-credit': [{'name': 'Artist'}],
            'length': 180000, 'releases': list(releases), **extra}


def run_pending(music):
    pending = [(identity, row) for identity, row, at in music._pending_identification() if at <= music.now()]
    music._identify(pending, music._identity_epoch)


@pytest.mark.parametrize('releases,album,year', [
    ([{'id': 'release-1', 'title': 'Original Album', 'date': '1997-04-01'}], 'Original Album', '1997'),
    ([{'id': 'release-1', 'title': 'Original Album', 'date': '1997'},
      {'id': 'release-2', 'title': 'Original Album', 'date': '2002'}], 'Original Album', '1997'),
    ([{'id': 'release-1', 'title': 'Original Album', 'date': '1997'},
      {'id': 'release-2', 'title': 'Compilation', 'date': '2002'}], None, '1997'),
    ([], None, None),
])
def test_identification_retains_release_choices_and_publishes_supported_facts(
        store, registered, monkeypatch, releases, album, year):
    music, row = registered
    document = details(releases, disambiguation='original recording', isrcs=['GBEXAMPLE001'])
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_args, **_kwargs: document)
    music._identify([('local-file', row)], music._identity_epoch)
    saved = music.snapshot['files']['local-file']['identification']
    assert saved['verified']
    assert saved['musicbrainz'] == document
    assert saved['release_details'] == releases
    source = store.conn.execute("SELECT * FROM track_sources WHERE local_id='local-file'").fetchone()
    assert (source['title'], source['artist'], source['album'], source['mb_year']) == (
        'Identified Song', 'Artist', album, year)
    assert source['available']
    fields = ['title', 'artist', *(['album'] if album else []), *(['mb_year'] if year else [])]
    assert set(metadata_writes.selected_sources(store.conn, source['id'], fields).values()) == {'musicbrainz'}
    history = list(store.conn.execute("SELECT field,value FROM recording_metadata_history "
                                     "WHERE entry_id=? AND source='musicbrainz'", (source['id'],)))
    assert {(event['field'], str(event['value'])) for event in history} >= {
        ('title', 'Identified Song'), ('artist', 'Artist'), *({('mb_year', year)} if year else set())}
    assert store.tracks.load_local_music(101)['files']['local-file']['identification'] == saved
    assert music.catalog['tracks']['local-file']['available']
    assert str(music.catalog['tracks']['local-file']['year'] or '') == (year or '')


def test_first_release_date_uses_the_normal_musicbrainz_projection(store, registered, monkeypatch):
    music, row = registered
    document = details([{'id': 'release-1', 'title': 'Reissue', 'date': '2020'}],
                       **{'first-release-date': '1985-02'})
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_args, **_kwargs: document)
    music._identify([('local-file', row)], music._identity_epoch)
    assert music.snapshot['files']['local-file']['identification']['year'] == '1985'
    assert music.catalog['tracks']['local-file']['year'] == '1985'


def save_old_identification(music, row, **extra):
    match = {'verified': True, 'recording_id': REFERENCE, 'title': 'Identified Song', 'artist': 'Artist',
             'duration': 180, 'matcher': 'acoustid-musicbrainz-v1', **extra}
    music._publish({**music.snapshot, 'files': {'local-file': {**row, 'identification': match}}})
    return match


def test_saved_identification_gets_metadata_once_without_audio_matching(store, registered, monkeypatch):
    music, row = registered
    old = save_old_identification(music, row, album='Previously unique')
    source_before = store.conn.execute("SELECT id,recording_id FROM track_sources WHERE local_id='local-file'").fetchone()
    calls = []
    document = details([{'id': 'release-1', 'title': 'Original Album', 'date': '1997'},
                        {'id': 'release-2', 'title': 'Compilation', 'date': '2002'}])
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_kwargs:
                        calls.append(reference) or document)
    monkeypatch.setattr(music, '_identify_audio', lambda *_args: pytest.fail('Identity already established'))
    run_pending(music)
    refreshed = music.snapshot['files']['local-file']['identification']
    assert refreshed['recording_id'] == old['recording_id']
    assert refreshed['verified']
    assert refreshed['year'] == '1997'
    assert 'album' not in refreshed
    assert refreshed['musicbrainz'] == document
    assert tuple(store.conn.execute("SELECT id,recording_id FROM track_sources WHERE local_id='local-file'").fetchone()) == tuple(source_before)
    assert music.catalog['tracks']['local-file']['available']
    run_pending(music)  # Catalog references are a subsequent metadata-only pass.
    assert calls == [REFERENCE]
    assert not list(music._pending_identification())


def test_provider_outage_preserves_identification_and_defers_remaining_metadata(
        store, registered, monkeypatch):
    music, row = registered
    save_old_identification(music, row)
    calls = []

    def unavailable(reference, **_kwargs):
        calls.append(reference)
        raise IntegrationUnavailable('musicbrainz', 'Temporarily unavailable', 1000)

    monkeypatch.setattr(musicbrainz, 'recording_details', unavailable)
    monkeypatch.setattr(music, '_identify_audio', lambda *_args: pytest.fail('Identity already established'))
    run_pending(music)
    assert music.catalog['tracks']['local-file']['available']
    assert music.snapshot['files']['local-file']['identification']['verified']
    pending, = music._pending_identification()
    assert pending[2] >= 1000
    restarted = local_music.LocalMusic(store, music.work, lambda: False, now=lambda: 100)
    assert list(restarted._pending_identification())[0][2] >= 1000
    run_pending(music)
    assert calls == [REFERENCE]


def test_missing_provider_record_does_not_erase_usable_identity(registered, monkeypatch):
    music, row = registered
    old = save_old_identification(music, row)

    def missing(*_args, **_kwargs):
        raise HTTPError('https://musicbrainz.org/ws/2/recording/' + REFERENCE, 404, 'missing', {}, None)

    monkeypatch.setattr(musicbrainz, 'recording_details', missing)
    run_pending(music)
    assert music.snapshot['files']['local-file']['identification'] == {**old, 'release_details': []}
    assert music.catalog['tracks']['local-file']['available']
    run_pending(music)
    assert not list(music._pending_identification())


def test_metadata_refresh_preserves_explicit_corrections(store, registered, monkeypatch):
    music, row = registered
    save_old_identification(music, row)
    assert music.edit_metadata('local-file', {'album': 'My album', 'year': '2005'})
    source = store.conn.execute("SELECT id FROM track_sources WHERE local_id='local-file'").fetchone()[0]
    store.metadata_choices.choose(source, 'title', 'My chosen title', now=90)
    document = details([{'id': 'release-1', 'title': 'Original Album', 'date': '1997'}])
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_args, **_kwargs: document)
    run_pending(music)
    track = store.conn.execute('SELECT title,album,mb_year FROM catalog_tracks WHERE id=?', (source,)).fetchone()
    assert tuple(track) == ('My chosen title', 'My album', '2005')
    saved = music.snapshot['files']['local-file']['identification']
    assert saved['album'] == 'Original Album'
    assert saved['year'] == '1997'
    from yt_playlist.repos.state_document_files import LOCAL
    assert LOCAL.read(store.conn, 'file:local-file')['details']['identification']['musicbrainz'] == document


def test_replaced_file_cannot_receive_stale_metadata(registered, monkeypatch):
    music, row = registered
    old = save_old_identification(music, row)

    def replaced(*_args, **_kwargs):
        from pathlib import Path
        (Path(row['root']) / row['file']).write_bytes(b'a different file and a different audio revision')
        return details([{'id': 'release-1', 'title': 'Wrong for replacement', 'date': '1997'}])

    monkeypatch.setattr(musicbrainz, 'recording_details', replaced)
    run_pending(music)
    saved = music.snapshot['files']['local-file']
    assert saved['identification'] == old
    assert saved['identity_evidence']['reason'] == 'file_changed'
    assert not list(music._pending_identification())
