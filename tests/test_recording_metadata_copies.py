"""Storage copies share identity through metadata without YouTube audio or MBIDs."""
import json
from types import SimpleNamespace

import pytest

from tests.web.test_recording_ratings import identified_local
from yt_playlist.library.local_music import LocalMusic
from yt_playlist.library.local_audio_files import file_revision


@pytest.fixture(autouse=True)
def quiet_identification_retries(monkeypatch):
    # Metadata association is the subject here; recurring execution is covered
    # by the LocalMusic/coordinator lifecycle checks.
    monkeypatch.setattr(LocalMusic, '_schedule_retry', lambda self: None)


def unidentified_local(store, tmp_path, filename, **metadata):
    path = tmp_path / filename
    path.write_bytes(b'local audio fixture')
    row = {'root': str(tmp_path), 'file': filename, 'revision': file_revision(path.stat()),
           'title': path.stem, 'artist': '', 'duration': 180, **metadata}
    snapshot = {'folders': {str(tmp_path): {'available': True}}, 'files': {'local-song': row}}
    store.tracks.publish_local_music(snapshot, 20)
    return store.tracks.load_local_music(20)


@pytest.mark.parametrize('local_first', [False, True])
@pytest.mark.parametrize('filename,title,artist,duration', [
    ('Alastor - Opium (Stan Kolev Remix).mp3', 'Opium (Stan Kolev Remix)', 'Alastor', 232),
    ("Black Loops - Don't Think 'bout It.mp3", "Don't Think 'bout It", 'Black Loops', 397),
    ('Brown Sabbath - Planet Caravan (feat. David Jimenez).mp3',
     'Planet Caravan (feat. David Jimenez)', 'Brown Sabbath', 431),
    ('Rad&Co - Break Ya Neck.mp3', 'Break Ya Neck', 'Rad&Co', 278),
    ('Ticon - 1987.mp3', '1987', 'Ticon', 506),
    ('We Are Jazz - Bad Timing.mp3', 'Bad Timing', 'We Are Jazz', 223),
])
def test_filename_association_needs_no_musicbrainz_identity(
        store, tmp_path, local_first, filename, title, artist, duration):
    evidence = {'reason': 'ambiguous', 'candidates': [{'recording_id': 'first'}, {'recording_id': 'second'}]}
    if local_first:
        unidentified_local(store, tmp_path, filename, duration=duration, identity_evidence=evidence)
        music = LocalMusic(store, SimpleNamespace(accepting=False), lambda: False)
    store.tracks.upsert_track('metadata-copy', title, artist, duration_s=duration + 1, available=True)
    youtube = store.tracks.recording_for_source('metadata-copy')
    if not local_first:
        unidentified_local(store, tmp_path, filename, duration=duration, identity_evidence=evidence)
        music = LocalMusic(store, SimpleNamespace(accepting=False), lambda: False)
    assert store.tracks.recording_for_source('local-song') == youtube
    row = music.snapshot['files']['local-song']
    assert 'identification' not in row
    assert row['identity_evidence'] == evidence
    assert row['source_association']['basis'] == 'recording_metadata'
    assert next(music.local_tracks())['identified']
    assert music.identity_review('local-song')['source_match']['video_id'] == 'metadata-copy'
    assert store.conn.execute('SELECT mb_recording_id FROM recordings WHERE id=?', (youtube,)).fetchone()[0] is None
    # Refresh and restart retain the match without inventing a MusicBrainz ID.
    music._publish(music.snapshot)
    restarted = LocalMusic(store, SimpleNamespace(accepting=False), lambda: False)
    assert store.tracks.recording_for_source('local-song') == youtube
    assert restarted.identity_review('local-song')['source_match']['basis'] == 'recording_metadata'
    review = restarted.identity_review('local-song')
    assert restarted.review_identity('local-song', review['token'], 'unlink_source', 'metadata-copy')
    assert store.tracks.recording_for_source('local-song') != youtube
    store.tracks.associate_local_metadata(30)
    assert store.tracks.recording_for_source('local-song') != youtube
    review = restarted.identity_review('local-song')
    assert restarted.review_identity('local-song', review['token'], 'undo', '')
    assert store.tracks.recording_for_source('local-song') == youtube


def test_saved_youtube_names_can_supply_artist_for_title_only_file(store, tmp_path):
    store.tracks.upsert_track('I_NKwXgm738', 'Lay Back', 'AG Swifty', duration_s=235, available=True)
    store.tracks.upsert_track('wrong-artist', 'Lay Back', 'Rad&Co', duration_s=301, available=True)
    snapshot = unidentified_local(store, tmp_path, 'Lay Back [I_NKwXgm738].opus', duration=235,
        identity_evidence={'reason': 'no_match', 'fallback': {'youtube_hints': [
            {'video_id': 'I_NKwXgm738', 'title': 'Lay Back', 'artist': 'AG Swifty & Brad Brunner',
             'credits': [{'name': 'AG Swifty'}, {'name': 'Brad Brunner'}], 'duration_s': 235}]}})
    recording = store.tracks.recording_for_source('local-song')
    assert recording == store.tracks.recording_for_source('I_NKwXgm738')
    assert recording != store.tracks.recording_for_source('wrong-artist')
    assert snapshot['files']['local-song']['source_association']['local']['basis'] == 'youtube_metadata'


def test_metadata_link_does_not_suppress_local_audio_identification(store, tmp_path, monkeypatch):
    from yt_playlist.library import local_music

    store.tracks.upsert_track('metadata-copy', 'Song', 'Artist', duration_s=180, available=True)
    unidentified_local(store, tmp_path, 'Artist - Song.mp3')
    music = LocalMusic(store, SimpleNamespace(accepting=False), lambda: False)
    monkeypatch.setattr(local_music.acoustid, 'configured', lambda _: True)
    assert music.snapshot['files']['local-song']['source_association']['basis'] == 'recording_metadata'
    assert [(identity, deadline) for identity, _, deadline in music._pending_identification()] == [('local-song', 0)]


def test_listener_correction_during_comparison_prevents_stale_association(store, tmp_path, monkeypatch):
    # Supply the comparison's earlier observations after a listener edit. The
    # publisher must leave the current file and its new names alone.
    with monkeypatch.context() as patch:
        patch.setattr(store.tracks, 'associate_local_metadata', lambda *args, **kwargs: None)
        store.tracks.upsert_track('metadata-copy', 'Song', 'Artist', duration_s=180, available=True)
        snapshot = unidentified_local(store, tmp_path, 'Artist - Song.mp3')
        observed = store.tracks.repository.local_youtube_metadata_sources()
        corrected = {**snapshot['files']['local-song'], 'metadata': {'artist': 'Other Artist'}}
        store.tracks.publish_local_music({**snapshot, 'files': {'local-song': corrected}}, 25, previous=snapshot)
    monkeypatch.setattr(store.tracks.repository, 'local_youtube_metadata_sources', lambda *_: observed)
    store.tracks.associate_local_metadata(30)
    row = store.tracks.load_local_music(30)['files']['local-song']
    assert row['metadata'] == {'artist': 'Other Artist'}
    assert 'source_association' not in row
    assert store.tracks.recording_for_source('local-song') != store.tracks.recording_for_source('metadata-copy')


@pytest.mark.parametrize('metadata', [
    {'tagged': True, 'title': 'Other Song', 'artist': 'Other Artist'},
    {'original_tags': {'stream': {'title': 'Other Song', 'artist': 'Other Artist'}}},
    {'metadata': {'title': 'Other Song', 'artist': 'Other Artist'}},
])
def test_tags_and_listener_corrections_win_over_filename(store, tmp_path, metadata):
    store.tracks.upsert_track('filename-copy', 'Song', 'Artist', duration_s=180, available=True)
    unidentified_local(store, tmp_path, 'Artist - Song.mp3', **metadata)
    assert store.tracks.recording_for_source('local-song') != store.tracks.recording_for_source('filename-copy')


def test_unidentified_file_does_not_choose_between_distinct_catalog_recordings(store, tmp_path):
    store.tracks.upsert_track('first', 'Song', 'Artist', duration_s=180, available=True)
    store.tracks.upsert_track('second', 'Song', 'Artist', duration_s=181, available=True)
    snapshot = unidentified_local(store, tmp_path, 'Artist - Song.mp3')
    assert 'source_association' not in snapshot['files']['local-song']
    assert store.tracks.recording_for_source('local-song') not in {
        store.tracks.recording_for_source('first'), store.tracks.recording_for_source('second')}


def test_metadata_copy_does_not_require_or_invent_a_youtube_musicbrainz_identity(store, tmp_path):
    # YouTube has no audio identification in the approved matching workflow.
    # A unique metadata match can associate sources without claiming an MBID.
    store.tracks.upsert_track('unverified-upload', 'Song', 'Artist', duration_s=180, available=True)
    upload = store.tracks.recording_for_source('unverified-upload')
    snapshot = unidentified_local(store, tmp_path, 'Artist - Song.mp3')
    assert store.tracks.recording_for_source('local-song') == upload
    row = snapshot['files']['local-song']
    assert row['source_association']['basis'] == 'recording_metadata'
    assert row['source_association']['confirmed']
    assert 'identification' not in row
    assert store.conn.execute('SELECT mb_recording_id FROM recordings WHERE id=?', (upload,)).fetchone()[0] is None


@pytest.mark.parametrize('title,artist,duration', [
    ('Song (Live)', 'Artist', 180), ('Song (Extended Mix)', 'Artist', 180),
    ('Song (Remix)', 'Artist', 180), ('Song', 'Other Artist', 180),
    ('Song', 'Artist', None), ('Song', 'Artist', 185),
])
def test_filename_does_not_erase_missing_or_conflicting_source_metadata(store, tmp_path, title, artist, duration):
    store.tracks.upsert_track('candidate', title, artist, duration_s=duration, available=True)
    snapshot = unidentified_local(store, tmp_path, 'Artist - Song.mp3')
    assert 'source_association' not in snapshot['files']['local-song']
    assert store.tracks.recording_for_source('local-song') != store.tracks.recording_for_source('candidate')


def test_unlink_cannot_be_undone_automatically_through_another_upload_of_the_same_recording(store, tmp_path):
    store.tracks.upsert_track('first', 'Song', 'Artist', duration_s=180, available=True)
    recording = store.tracks.recording_for_source('first')
    store.tracks.upsert_track('second', 'Song', 'Artist', duration_s=180, available=True)
    store.tracks.associate_youtube_item('second', recording, source='review',
        evidence={'same_recording': True}, now=10, same_recording=True)
    unidentified_local(store, tmp_path, 'Artist - Song.mp3')
    music = LocalMusic(store, SimpleNamespace(accepting=False), lambda: False)
    review = music.identity_review('local-song')
    assert music.review_identity('local-song', review['token'], 'unlink_source', review['source_match']['video_id'])
    store.tracks.associate_local_metadata(30)
    assert store.tracks.recording_for_source('local-song') != recording


@pytest.mark.parametrize('local_first', [False, True])
def test_metadata_joins_both_import_orders_and_keeps_short_edits_separate(store, tmp_path, local_first):
    if local_first:
        recording = identified_local(store, tmp_path)
    store.tracks.upsert_track('same-copy', 'Song', 'Artist', 'Compilation', 181, 1)
    store.tracks.upsert_track('short-edit', 'Song', 'Artist', duration_s=130, available=True)
    if not local_first:
        recording = identified_local(store, tmp_path)
    assert store.tracks.recording_for_source('same-copy') == recording
    assert store.tracks.recording_for_source('short-edit') != recording
    history = json.loads(store.conn.execute(
        "SELECT association_history FROM track_sources WHERE video_id='same-copy'").fetchone()[0])
    assert history[-1][3] == 'recording_metadata'
    assert json.loads(history[-1][4])['local']['duration'] == 180
    # A later file refresh must keep the same canonical recording.
    music = LocalMusic(store, SimpleNamespace(accepting=False), lambda: False)
    music._publish(music.snapshot)
    assert store.tracks.recording_for_source('same-copy') == recording


@pytest.mark.parametrize('title,artist,duration', [
    ('Song (Live)', 'Artist', 180), ('Song (Radio Edit)', 'Artist', 180),
    ('Song (Remix)', 'Artist', 180), ('Song', 'Other Artist', 180),
    ('Song', 'Artist', None), ('Song', 'Artist', 185)])
def test_insufficient_or_different_version_metadata_does_not_merge(store, tmp_path, title, artist, duration):
    recording = identified_local(store, tmp_path)
    store.tracks.upsert_track('different', title, artist, duration_s=duration, available=True)
    assert store.tracks.recording_for_source('different') != recording


def test_startup_matches_preexisting_copies_without_reimport(store, tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(store.tracks, 'associate_local_metadata', lambda *args, **kwargs: None)
        recording = identified_local(store, tmp_path)
        store.tracks.upsert_track('old-copy', 'Song', 'Artist', duration_s=180, available=True)
    assert store.tracks.recording_for_source('old-copy') != recording
    scheduled = []
    work = SimpleNamespace(accepting=True, start_worker=lambda target, **kwargs: scheduled.append(target),
                           coordinator=SimpleNamespace(cancel=lambda key: None),
                           schedule=lambda *args, **kwargs: None)
    music = LocalMusic(store, work, lambda: False)
    monkeypatch.setattr(music, '_schedule_retry', lambda: None)
    music.schedule_identification()
    assert scheduled == [music._associate_metadata]
    scheduled[0]()
    assert store.tracks.recording_for_source('old-copy') == recording


def test_explicit_youtube_unlink_vetoes_metadata_reassociation(store, tmp_path):
    recording = identified_local(store, tmp_path)
    store.tracks.upsert_track('reviewed', 'Song', 'Artist', duration_s=180, available=True)
    # The listener can contradict an automatic association through recording review.
    store.tracks.edit_recording_relationships('reviewed', 'confirm_musicbrainz_recording', now=30,
        reference='b6e98506-5896-47ba-8a99-af2dd8cebb18', candidate=None, expected_recording=recording)
    review = store.tracks.recording_relationships('reviewed')['recording_review']
    store.tracks.edit_recording_relationships('reviewed', 'unlink_musicbrainz_recording', now=31,
        expected_recording=recording, expected_review=review['id'])
    separated = store.tracks.recording_for_source('reviewed')
    assert separated != recording
    store.tracks.associate_local_metadata(32)
    assert store.tracks.recording_for_source('reviewed') == separated


def test_equally_matching_distinct_local_recordings_are_not_picked_by_order(store, tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(store.tracks, 'associate_local_metadata', lambda *args, **kwargs: None)
        first = identified_local(store, tmp_path)
        snapshot = store.tracks.load_local_music(1)
        duplicate = {**snapshot['files']['local-song'], 'file': 'other.mp3',
                     'identification': {**snapshot['files']['local-song']['identification'],
                                       'recording_id': 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'}}
        store.tracks.publish_local_music({**snapshot, 'files': {**snapshot['files'], 'other-local': duplicate}}, 2)
        store.tracks.upsert_track('ambiguous', 'Song', 'Artist', duration_s=180, available=True)
    original = store.tracks.recording_for_source('ambiguous')
    store.tracks.associate_local_metadata(3)
    assert store.tracks.recording_for_source('ambiguous') == original != first


@pytest.mark.parametrize('local_first', [False, True])
def test_identification_keeps_filename_version_and_musicbrainz_disambiguation(store, tmp_path, local_first):
    def local():
        return unidentified_local(store, tmp_path, 'U2 - One (Songs Of Surrender).mp3', duration=216,
            identification={'verified': True, 'recording_id': '6042ae0b-fcf2-4890-bc80-9e439fce67fb',
                'title': 'One', 'artist': 'U2', 'disambiguation': 'Songs of Surrender version'})

    if local_first:
        local()
    store.tracks.upsert_track('original', 'One', 'U2', duration_s=216, available=True)
    store.tracks.upsert_track('other-mix', 'One (Apollo 440 Ambient Mix)', 'U2', duration_s=216, available=True)
    store.tracks.upsert_track('surrender', 'One (Songs Of Surrender)', 'U2', duration_s=217, available=True)
    if not local_first:
        local()
    recording = store.tracks.recording_for_source('local-song')
    assert store.tracks.recording_for_source('surrender') == recording
    assert store.tracks.recording_for_source('original') != recording
    assert store.tracks.recording_for_source('other-mix') != recording
    music = LocalMusic(store, SimpleNamespace(accepting=False), lambda: False)
    music._publish(music.snapshot)
    assert store.tracks.recording_for_source('surrender') == recording


@pytest.mark.parametrize('credit', ['complete', 'missing-collaborator', 'different-collaborator', 'corrected'])
def test_matching_uses_complete_provider_backed_credits_and_respects_artist_corrections(
        store, tmp_path, monkeypatch, credit):
    audiofly = {'name': 'Audiofly', 'id': 'aba90b6e-0525-478d-85fb-2222731b0e3c'}
    patrice = {'name': 'Patrice Bäumel', 'id': 'b30f885e-5253-4275-9821-dfe37948be97'}
    other = {'name': 'Other artist', 'id': 'a3cb23fc-acd3-4ce0-8f36-1e5aa6a18432'}
    with monkeypatch.context() as patch:
        patch.setattr(store.tracks, 'associate_local_metadata', lambda *args, **kwargs: None)
        source = store.tracks.upsert_track('mixed', 'Atacama (Mixed)', 'Audiofly', duration_s=379, available=True)
        members = [audiofly, patrice] if credit in ('complete', 'corrected') else (
            [audiofly] if credit == 'missing-collaborator' else [audiofly, other])
        store.artists.observe(source, 'Audiofly', members, source='musicbrainz', now=10)
        # The actual upload retains its full performing credit despite the
        # shortened display name. Give this fixture that same provider evidence.
        youtube_members = []
        with store.artists.repository.transaction():
            for index, member in enumerate(members):
                artist = store.artists.repository.provider_id('musicbrainz', member['id'])
                browse = f'UC-atacama-performer-{index}'
                store.artists.repository.add_provider(artist, 'youtube', browse)
                youtube_members.append({'name': member['name'], 'id': browse})
        store.artists.observe(source, 'Audiofly', youtube_members, source='youtube', now=10)
        if credit == 'corrected':
            store.metadata_choices.choose(source, 'artist', 'Different artist', now=11)
        unidentified_local(store, tmp_path, 'Audiofly - Atacama (Mixed).mp3', duration=378,
            identification={'verified': True, 'recording_id': '67dcdc42-d267-4ee6-9a09-11aa02454688',
                'title': 'Atacama', 'artist': 'Audiofly & Patrice Bäumel', 'artist_credit': [audiofly, patrice],
                'disambiguation': 'part of “Global Underground: Select 3” DJ-mix'})
    if credit == 'complete':
        from yt_playlist.library import local_catalog_matching, local_filename_formats
        from yt_playlist.core.local_source_policy import metadata_conflicts
        from yt_playlist.core.track_policy import equivalent_recording_metadata
        inputs = store.tracks.repository.local_youtube_metadata_sources()
        local = next(row for row in inputs if row['local_id'])
        youtube = next(row for row in inputs if row['video_id'])
        assert local['performer_ids'] == youtube['performer_ids'], inputs
        saved = json.loads(local['local_details'])
        names = local_catalog_matching.names(saved, local, local_filename_formats.DEFAULTS)
        assert names, inputs
        assert any(equivalent_recording_metadata(named, youtube)
                   and not metadata_conflicts(saved, youtube, named=named) for named in names), (names, youtube)
    store.tracks.associate_local_metadata(30)
    same = store.tracks.recording_for_source('mixed') == store.tracks.recording_for_source('local-song')
    assert same is (credit == 'complete')


@pytest.mark.parametrize('version', ['Mixed', 'Unmixed'])
def test_explicit_version_never_matches_an_unqualified_or_conflicting_version(store, tmp_path, version):
    store.tracks.upsert_track('unknown', 'Atacama', 'Audiofly', duration_s=378, available=True)
    store.tracks.upsert_track('opposite', f'Atacama ({"Unmixed" if version == "Mixed" else "Mixed"})',
                              'Audiofly', duration_s=378, available=True)
    snapshot = unidentified_local(store, tmp_path, f'Audiofly - Atacama ({version}).mp3', duration=378)
    assert 'source_association' not in snapshot['files']['local-song']
