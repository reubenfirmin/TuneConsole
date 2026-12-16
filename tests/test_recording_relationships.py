"""Local song relationships and playlist exclusion retain exact recordings."""
from contextlib import closing
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import pytest

from tests.conftest import FakeClient, _track
from tests.store_fixture_support import file_consumer_store as store  # noqa: F401 - shared fixture
from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.core.metadata_values import corrected_field_bit
from yt_playlist.composition.store import Store
from yt_playlist.util.version_policy import VersionSelection, capture
from yt_playlist.library.playlist_commands import add_tracks_to_playlist
from yt_playlist.library.generated_acquisition import create_generated_playlist
from yt_playlist.providers.musicbrainz import PERFORMANCE_RELATION, work_candidate
from yt_playlist.rec.cluster_selection import ring
from yt_playlist.rec import catalog_work_grooming
from yt_playlist.rec.radio_policy import CandidateView, RadioPolicy
from yt_playlist.repos import version_group_rollout
from yt_playlist.repos import catalog_grooming, recording_relationships, worker_settings


def _add(store, video, title=None, artist=None):
    source = store.tracks.upsert_track(video, title or video, artist or video, video, 200, True)
    return store.tracks.catalog_subject(source)


def _edit(store, video, action='link', **options):
    store.tracks.edit_recording_relationships(video, action, now=20, **options)


def test_catalog_groomer_promotes_only_confirmed_whole_work_and_preserves_decisions(store):
    recording, other, work = [str(UUID(int=i)) for i in (801, 802, 803)]
    first = _add(store, 'first', 'Same song', 'Artist one')
    second = _add(store, 'second', 'Same song (Live)', 'Artist two')
    unconfirmed = _add(store, 'unconfirmed', 'Same song', 'Artist three')
    rejected = _add(store, 'rejected', 'Same song (Edit)', 'Artist four')
    subjects = {'first': first, 'second': second, 'rejected': rejected}
    for video, reference in (('first', recording), ('second', other), ('rejected', str(UUID(int=804)))):
        candidate = work_candidate(reference, _provider_payload(reference, work))
        _edit(store, video, 'confirm_musicbrainz_recording', reference=reference, candidate=candidate,
              expected_recording=subjects[video]['recording_id'])
    with store.conn.atomic():
        recording_relationships.offer_musicbrainz_composition(
            store.conn, unconfirmed['recording_id'], work_candidate(
                str(UUID(int=805)), _provider_payload(str(UUID(int=805)), work)), 21)
    suggestion = store.tracks.recording_relationships('rejected')['relationships'][0]
    _edit(store, 'rejected', 'reject', relationship=suggestion['id'])

    store.tracks.groom_catalog_batch(30)
    memberships = store.tracks.version_policy()['confirmed_memberships']
    assert memberships[first['identity_key']] == memberships[second['identity_key']]
    assert unconfirmed['identity_key'] not in memberships
    assert rejected['identity_key'] not in memberships
    assert store.tracks.recording_relationships('rejected')['relationships'][0]['status'] == 'rejected'
    provider_refs = [tuple(row) for row in store.conn.execute('''
        SELECT source,status FROM recording_identifiers WHERE recording_id=? AND entity_type='work'
        ORDER BY id''', (first['recording_id'],))]
    assert ('musicbrainz', 'accepted') in provider_refs
    assert ('user', 'accepted') not in provider_refs


@pytest.mark.parametrize(('title', 'album', 'expected'), [
    ('Crystal Castle', 'Global Underground #42: Patrice Bäumel - Berlin/Unmixed', 'unmixed'),
    ('Look At Me', 'Global Underground #42: Patrice Bäumel - Berlin/Mixed', 'mixed'),
    ('Song', 'Album / UNMIXED Version  ', 'unmixed'),
    ('Song', 'Album - Mixed Edit', 'mixed'),
    ('Song', 'Album: Unmixed', 'unmixed'),
    ('Song', 'Album | Mixed', 'mixed'),
    ('Song', 'Mixed', 'mixed'),
    ('Song (Mixed)', None, 'mixed'),
    ('Song', 'Album [Unmixed]', 'unmixed'),
    ('Song', 'Balance 030 (Un-Mixed Version)', 'unmixed'),
    ('Song', 'A State of Trance 550 (Unmixed Edits)', 'unmixed'),
    ('Song', 'A State Of Trance Classics, Vol. 7 (The Full Unmixed Versions)', 'unmixed'),
    ('Song', 'DJ-Kicks (Mixed Tracks)', 'mixed'),
    ('Song', 'Global Underground #42: Patrice Bäumel - Berlin (DJ Mix)', 'mixed'),
    ('Interference', 'Choo Choo Records Volume 1 (Continuous DJ Mix by Anthony Pappa)', 'mixed'),
    ('Gamelan', 'Choo Choo Records Volume 1 (Continuous DJ Mix By Anthony Pappa)', 'mixed'),
    ('The Love (Medway Remix)', 'Atomic Trance (Continuous DJ Mix by Liam Kennedy)', 'mixed'),
    ('Song', 'Atomic Trance (Continuous DJ Mix By Liam Kennedy)', 'mixed'),
    ('Song', 'Album / Continuous DJ Mix by Artist', 'mixed'),
    ('Song', 'Album [DJ Mix by Artist]', 'mixed'),
    ('Song', 'Album [Continuous DJ Mix]', 'mixed'),
    ('Song', 'Colorscapes Volume Eight - Mixed by PRAANA & Estiva', 'mixed'),
    ('Song', 'Bedrock XX (Mixed & Compiled by John Digweed)', 'mixed'),
    ('Song', "'Pure' Euphoria - Level 4 - Digitally Mixed by Matt Darey (CD1)", 'mixed'),
    ('Song', 'In Dub mixed by Ott', 'mixed'),
    ('Mixed Emotions', 'Unmixed Feelings', None),
    ('Song / Mixed', 'Unmixed Emotions / More Songs', None),
    ('Song - Unmixed', 'Remixed', None),
    ('Song', 'Album/Mixed by Artist', 'mixed'),
    ('Song', 'Album/Mixed Feelings', None),
    ('Song', 'Album-Unmixed', None),
    ('Song', 'Shpongle Remixed', None),
    ('Mixed by Artist', 'Another album', None),
    ('Continuous DJ Mix by Artist', 'Another album', None),
    ('Song', 'Continuous DJ Mix Feelings', None),
    ('Song', 'Album [Continuous DJ Mix by]', None),
    ('Song', 'Album (Unmixed) [Continuous DJ Mix by Artist]', None),
    ('Song (Mixed)', 'Album/Unmixed', None),
    ('Song', 'Album (Mixed)/Unmixed', None),
])
def test_mix_context_uses_explicit_release_labels(title, album, expected):
    assert catalog_grooming._mix_context({'orig_title': title, 'album': album}) == expected


def test_catalog_groomer_resumes_batched_sweep_and_revisits_later_metadata(store, monkeypatch):
    monkeypatch.setattr(catalog_grooming, 'BATCH_SIZE', 1)
    _add(store, 'a', 'Song (Mixed)')
    _add(store, 'b', 'Song (Unmixed)')
    _add(store, 'c', 'Song (Remix)')
    store.tracks.groom_catalog_batch(30)
    state = catalog_grooming._state(store.conn)
    assert state['source_cursor'] > 0
    assert not state['sources_done']
    with closing(Store(store._db_path).conn) as conn:
        assert catalog_grooming._state(conn)['source_cursor'] == state['source_cursor']
    for _ in range(10):
        store.tracks.groom_catalog_batch(30)
    contexts = dict(store.conn.execute('SELECT video_id,mix_context FROM track_sources'))
    assert {video: contexts[video] for video in ('a', 'b', 'c')} == {
        'a': 'mixed', 'b': 'unmixed', 'c': None}
    assert not store.tracks.catalog_groom_due(30)
    _edit(store, 'a', 'mix_context', mix_context='unmixed')
    with store.conn.atomic():
        store.conn.execute("UPDATE track_sources SET album='Album (Mixed)' WHERE video_id='c'")
        store.conn.execute("UPDATE track_sources SET orig_title='Changed (Mixed)' WHERE video_id='b'")
    store.tracks.groom_catalog_batch(30 + catalog_grooming.REVISIT_SECONDS)
    for _ in range(10):
        store.tracks.groom_catalog_batch(30 + catalog_grooming.REVISIT_SECONDS)
    contexts = dict(store.conn.execute('SELECT video_id,mix_context FROM track_sources'))
    assert contexts['c'] == 'mixed'
    assert contexts['b'] == 'mixed'
    assert contexts['a'] == 'unmixed'
    _edit(store, 'c', 'mix_context', mix_context=None)
    store.tracks.groom_catalog_batch(30 + 2 * catalog_grooming.REVISIT_SECONDS)
    for _ in range(10):
        store.tracks.groom_catalog_batch(30 + 2 * catalog_grooming.REVISIT_SECONDS)
    assert store.conn.execute("SELECT mix_context FROM track_sources WHERE video_id='c'").fetchone()[0] is None


def test_album_mix_suffix_sweep_resumes_and_preserves_listener_choices(store, monkeypatch):
    monkeypatch.setattr(catalog_grooming, 'BATCH_SIZE', 1)
    for video in ('mixed', 'unmixed', 'listener-choice', 'listener-blank', 'incidental', 'continuous'):
        _add(store, video, 'Mixed Emotions' if video == 'incidental' else 'Song')
        with store.conn.atomic():
            store.conn.execute('UPDATE track_sources SET album=? WHERE video_id=?',
                               ('Album/Unmixed' if video != 'mixed' else 'Album/Mixed', video))
    with store.conn.atomic():
        store.conn.execute("UPDATE track_sources SET album='Album (Continuous DJ Mix By Artist)' "
                           "WHERE video_id IN ('continuous','listener-choice','listener-blank')")
        store.conn.execute("UPDATE track_sources SET album='Unmixed Feelings' WHERE video_id='incidental'")
    _edit(store, 'listener-choice', 'mix_context', mix_context='unmixed')
    _edit(store, 'listener-blank', 'mix_context', mix_context=None)
    store.tracks.groom_catalog_batch(30)
    cursor = catalog_grooming._state(store.conn)['source_cursor']
    with closing(Store(store._db_path).conn) as restarted:
        assert catalog_grooming._state(restarted)['source_cursor'] == cursor
        for _ in range(10):
            with restarted.atomic():
                batch = catalog_grooming.prepare_batch(restarted, 30)
                catalog_grooming.groom_batch(restarted, 30, batch)
    assert not store.tracks.catalog_groom_due(30)
    contexts = dict(store.conn.execute('SELECT video_id,mix_context FROM track_sources'))
    assert {video: contexts[video] for video in ('mixed', 'unmixed', 'listener-choice',
                                               'listener-blank', 'incidental', 'continuous')} == {
        'mixed': 'mixed', 'unmixed': 'unmixed', 'listener-choice': 'unmixed',
        'listener-blank': None, 'incidental': None, 'continuous': 'mixed'}


def test_mix_labels_on_unresolved_and_local_sources_resume_without_youtube(store, tmp_path, monkeypatch):
    from tests.test_local_source_storage import snapshot

    monkeypatch.setattr(catalog_grooming, 'BATCH_SIZE', 1)
    expected = {}
    for context in ('mixed', 'unmixed'):
        source = store.tracks.observe_track_entry(
            None, 'Electrical Phenomena (Remake)', 'Reeko',
            album='Berlin (DJ Mix)' if context == 'mixed' else 'Berlin/Unmixed',
            source_ref='collection-' + context)
        expected[source] = context
    local = snapshot(tmp_path)
    for index, context in enumerate(('mixed', 'unmixed')):
        local['files'][f'local-file-{index}']['album'] = 'Local album/' + context.title()
    store.tracks.publish_local_music(local, 10)
    expected.update({row['id']: 'mixed' if row['local_id'] == 'local-file-0' else 'unmixed'
                     for row in store.conn.execute(
                         "SELECT id,local_id FROM track_sources WHERE source_type='local'")})
    assert {row[0] for row in store.conn.execute('SELECT source_type FROM track_sources')} == {
        'local', 'unresolved'}

    store.tracks.groom_catalog_batch(30)
    state = catalog_grooming._state(store.conn)
    assert not state['sources_done']
    assert store.conn.execute('SELECT count(*) FROM track_sources WHERE mix_context IS NOT NULL').fetchone()[0] == 1
    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert catalog_grooming._state(restarted.conn)['source_cursor'] == state['source_cursor']
        for _ in range(10):
            restarted.tracks.groom_catalog_batch(30)
        assert not restarted.tracks.catalog_groom_due(30)
        assert dict(restarted.conn.execute('SELECT id,mix_context FROM track_sources')) == expected
        assert not restarted.conn.execute('SELECT 1 FROM track_sources WHERE video_id IS NOT NULL').fetchone()


def test_official_album_track_grooming_groups_song_without_claiming_exact_recording(store):
    def official(video, *, album='Album', duration=268, artist_id='artist-1',
                 video_type='MUSIC_VIDEO_TYPE_ATV', library=True):
        source = store.tracks.upsert_track(video, 'One song', 'One artist', album, duration, True,
            video_type=video_type, artist_browse_id=artist_id,
            album_browse_id='album-' + video, library=library)
        return store.tracks.catalog_subject(source)

    first = official('first')
    second = official('second')
    compilation = official('compilation', album='Another album')
    wrong_duration = official('wrong-duration', duration=310)
    no_artist_id = official('no-artist-id', artist_id=None)
    unofficial = official('unofficial', video_type='MUSIC_VIDEO_TYPE_UGC')
    outside_scope = official('outside-scope', library=False)
    # An upgraded installation may have an earlier groomer's future checkpoint.
    with store.conn.atomic():
        worker_settings.save(store.conn, catalog_grooming.STATE, '{"next_at":100}')
    assert store.tracks.catalog_groom_due(30)
    store.tracks.groom_catalog_batch(30)
    def key(subject):
        return store.conn.execute('SELECT identity_key FROM recordings WHERE id=?',
                                  (subject['recording_id'],)).fetchone()[0]

    memberships = store.tracks.version_policy()['confirmed_memberships']
    assert memberships[key(first)] == memberships[key(second)] == memberships[key(compilation)]
    assert memberships[key(first)][0].startswith('youtube-song-version:')
    for candidate in (wrong_duration, no_artist_id, unofficial, outside_scope):
        assert key(candidate) not in memberships
    assert first['recording_id'] != second['recording_id']
    assert not store.tracks.recording_relationships('first')['musicbrainz_recordings']

    # Release changes refresh provenance without changing the song relationship.
    with store.conn.atomic():
        store.conn.execute("UPDATE track_sources SET album='Different album' WHERE video_id='second'")
    store.tracks.groom_catalog_batch(30 + catalog_grooming.REVISIT_SECONDS)
    assert store.tracks.version_policy()['confirmed_memberships'][key(first)] == \
        store.tracks.version_policy()['confirmed_memberships'][key(second)]

    # A listener split remains in force when matching provider data returns.
    with store.conn.atomic():
        store.conn.execute("UPDATE track_sources SET album='Album' WHERE video_id='second'")
    store.tracks.groom_catalog_batch(30 + 2 * catalog_grooming.REVISIT_SECONDS)
    group = next(row['id'] for row in store.tracks.recording_relationships('second')['relationships']
                 if row['kind'] == 'version_group' and row['status'] == 'accepted')
    _edit(store, 'second', 'split', relationship=group)
    store.tracks.groom_catalog_batch(30 + 3 * catalog_grooming.REVISIT_SECONDS)
    assert store.tracks.version_policy()['confirmed_memberships'][key(first)] != \
        store.tracks.version_policy()['confirmed_memberships'][key(second)]


@pytest.mark.parametrize('already_grouped', (False, True))
def test_official_album_match_respects_distinct_confirmed_compositions(store, already_grouped):
    subjects = {}
    for video in ('first-video', 'second-video'):
        source = store.tracks.upsert_track(
            video, 'One song', 'One artist', 'Album', 268, True,
            video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='artist-1',
            album_browse_id='album-' + video)
        subjects[video] = store.tracks.catalog_subject(source)
    subjects = {video: store.tracks.catalog_subject(subject['id'])
                for video, subject in subjects.items()}
    before = [tuple(row) for row in store.conn.execute(
        'SELECT id,video_id,recording_id FROM track_sources ORDER BY id')]
    first, second = (subject['identity_key'] for subject in subjects.values())
    if already_grouped:
        store.tracks.groom_catalog_batch(10)
        assert not VersionSelection(store.tracks.version_policy(), existing=[first]).permits(second)

    for video, reference in (('first-video', str(UUID(int=1901))),
                              ('second-video', str(UUID(int=1902)))):
        _edit(store, video, kind='performance_of', title=video,
              scheme='musicbrainz', work_reference=reference)

    # A correction changes eligibility immediately, even before the hourly
    # groomer can retire a previously accepted automatic album-track link.
    assert VersionSelection(store.tracks.version_policy(), existing=[first]).permits(second)
    store.tracks.groom_catalog_batch(30 + catalog_grooming.REVISIT_SECONDS)
    memberships = store.tracks.version_policy()['confirmed_memberships']
    assert not set(memberships[first]) & set(memberships[second])
    assert not store.conn.execute('''SELECT l.id FROM recording_relationships l
        LEFT JOIN recording_relationships n ON n.previous_id=l.id
        WHERE l.source='youtube_album_track' AND l.status='accepted' AND n.id IS NULL''').fetchall()
    assert [tuple(row) for row in store.conn.execute(
        'SELECT id,video_id,recording_id FROM track_sources ORDER BY id')] == before

    # Undo restores the earlier evidence boundary; a groomer withdrawal must not
    # become a permanent listener rejection of an otherwise compatible match.
    correction = store.tracks.recording_relationships('second-video')['undo_batches'][0]
    _edit(store, 'second-video', 'undo', batch=correction)
    store.tracks.groom_catalog_batch(30 + 2 * catalog_grooming.REVISIT_SECONDS)
    assert not VersionSelection(store.tracks.version_policy(), existing=[first]).permits(second)


@pytest.mark.parametrize('both_confirmed', (False, True))
def test_official_album_match_allows_compatible_composition_evidence(store, both_confirmed):
    subjects = {}
    for video in ('first-video', 'second-video'):
        source = store.tracks.upsert_track(
            video, 'One song', 'One artist', 'Album', 268, True,
            video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='artist-1',
            album_browse_id='album-' + video)
        subjects[video] = store.tracks.catalog_subject(source)
    subjects = {video: store.tracks.catalog_subject(subject['id'])
                for video, subject in subjects.items()}
    _edit(store, 'first-video', kind='performance_of', title='One composition',
          scheme='musicbrainz', work_reference=str(UUID(int=1901)))
    if both_confirmed:
        _edit(store, 'second-video', kind='performance_of',
              scheme='musicbrainz', work_reference=str(UUID(int=1901)))
    store.tracks.groom_catalog_batch(30)
    first, second = (subject['identity_key'] for subject in subjects.values())
    assert not VersionSelection(store.tracks.version_policy(), existing=[first]).permits(second)


@pytest.mark.parametrize('already_grouped', (False, True))
def test_official_album_match_does_not_treat_a_component_as_the_whole_song(store, already_grouped):
    subjects = {}
    for video in ('first-video', 'medley-video'):
        source = store.tracks.upsert_track(
            video, 'One song', 'One artist', 'Album', 268, True,
            video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='artist-1',
            album_browse_id='album-' + video)
        subjects[video] = store.tracks.catalog_subject(source)
    subjects = {video: store.tracks.catalog_subject(subject['id'])
                for video, subject in subjects.items()}
    first, medley = (subject['identity_key'] for subject in subjects.values())
    if already_grouped:
        store.tracks.groom_catalog_batch(10)
        assert not VersionSelection(store.tracks.version_policy(), existing=[first]).permits(medley)
    _edit(store, 'first-video', kind='performance_of', title='One composition',
          scheme='musicbrainz', work_reference=str(UUID(int=1901)))
    _edit(store, 'medley-video', kind='component_of',
          scheme='musicbrainz', work_reference=str(UUID(int=1901)))
    assert VersionSelection(store.tracks.version_policy(), existing=[first]).permits(medley)
    store.tracks.groom_catalog_batch(30 + catalog_grooming.REVISIT_SECONDS)
    assert VersionSelection(store.tracks.version_policy(), existing=[first]).permits(medley)


def test_provider_work_groomer_links_cover_without_confirming_candidate_recordings(store, monkeypatch):
    work, other_work = [str(UUID(int=i)) for i in (900, 901)]
    references = [str(UUID(int=i)) for i in (902, 903, 904, 905)]
    sources = []
    for video, title, artist, album, refs in (
            ('original', 'A song', 'Artist one', 'First album', references[:1]),
            ('cover', 'A song', 'Artist two', 'Second album', references[1:2]),
            ('ambiguous', 'A song', 'Artist three', 'Third album', references[2:])):
        source = store.tracks.upsert_track(video, title, artist, album, 200, True,
            video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='artist-' + video,
            album_browse_id='album-' + video)
        subject = store.tracks.catalog_subject(source)
        sources.append(subject)
        with store.conn.atomic():
            for reference in refs:
                store.conn.execute('''
                    INSERT INTO recording_identifiers(recording_id,scheme,entity_type,value,source,
                                                      input_video_id,status)
                    VALUES (?,'musicbrainz','recording',?,'musicbrainz',?,'candidate')
                ''', (subject['recording_id'], reference, video))

    metadata = {
        references[0]: ('A song', 'Artist one', 'First album', work),
        references[1]: ('A song', 'Artist two', 'Second album', work),
        references[2]: ('A song', 'Artist three', 'Third album', work),
        references[3]: ('A song', 'Artist three', 'Third album', other_work),
    }

    def details(reference, *, store):
        title, artist, album, composition = metadata[reference]
        return {'id': reference, 'title': title, 'length': 200000,
                'artist-credit': [{'name': artist, 'artist': {'name': artist}}],
                'releases': [{'title': album}],
                'relations': _provider_payload(reference, composition)['relations']}

    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_details', details)
    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_candidates',
        lambda title, artist, **_: [details(reference, store=store)
                                  for reference, row in metadata.items() if row[1] == artist])
    assert [catalog_work_grooming.run_one(store, 30) for _ in range(3)] == [True] * 3
    memberships = store.tracks.version_policy()['confirmed_memberships']
    keys = [store.conn.execute('SELECT identity_key FROM recordings WHERE id=?',
                               (subject['recording_id'],)).fetchone()[0] for subject in sources]
    assert memberships[keys[0]] == memberships[keys[1]]
    assert keys[2] not in memberships
    assert len({subject['recording_id'] for subject in sources}) == 3
    assert {row[0] for row in store.conn.execute('''
        SELECT DISTINCT status FROM recording_identifiers
        WHERE entity_type='recording' AND source='musicbrainz'
    ''')} == {'candidate'}
    assert not store.tracks.recording_relationships('cover')['musicbrainz_recordings']

    # Local revalidation must read the saved provider support in its evidence
    # vocabulary, including title/artist, without replacing either membership.
    relationships = [tuple(row) for row in store.conn.execute('''
        SELECT id,recording_id,kind,status FROM recording_relationships
        WHERE source='musicbrainz' ORDER BY id
    ''')]
    store.tracks.groom_catalog_batch(31)
    with closing(Store(store._db_path).conn) as restarted:
        with restarted.atomic():
            now = 31 + catalog_grooming.REVISIT_SECONDS
            batch = catalog_grooming.prepare_batch(restarted, now)
            catalog_grooming.groom_batch(restarted, now, batch)
    assert [tuple(row) for row in store.conn.execute('''
        SELECT id,recording_id,kind,status FROM recording_relationships
        WHERE source='musicbrainz' ORDER BY id
    ''')] == relationships
    assert store.tracks.version_policy()['confirmed_memberships'][keys[0]] == \
        store.tracks.version_policy()['confirmed_memberships'][keys[1]]

    # A changed release breaks the old provider support; the next sweep can
    # restore the link once the source and provider agree again.
    with store.conn.atomic():
        store.conn.execute("UPDATE track_sources SET album='Different album' WHERE video_id='cover'")
    store.tracks.groom_catalog_batch(32 + 2 * catalog_grooming.REVISIT_SECONDS)
    assert keys[1] not in store.tracks.version_policy()['confirmed_memberships']
    with store.conn.atomic():
        store.conn.execute("UPDATE track_sources SET album='Second album' WHERE video_id='cover'")
    assert not catalog_work_grooming.run_one(store, 31)
    assert [catalog_work_grooming.run_one(store, 32 + catalog_grooming.WORK_REVISIT_SECONDS)
            for _ in range(3)] == [True] * 3
    assert store.tracks.version_policy()['confirmed_memberships'][keys[0]] == \
        store.tracks.version_policy()['confirmed_memberships'][keys[1]]


@pytest.mark.parametrize('field,value', [
    ('orig_title', 'Different song'), ('orig_artist', 'Different artist'),
    ('album', 'Different release'), ('duration_s', 260),
    ('artist_browse_id', 'other-artist'), ('album_browse_id', 'other-album'),
    ('video_type', 'MUSIC_VIDEO_TYPE_UGC'), ('effective_available', 0),
    ('corrected_fields_mask', corrected_field_bit('orig_title')),
    ('reference', str(UUID(int=908))), ('reference_status', 'conflicting'),
    ('extra_reference', str(UUID(int=909))),
])
def test_provider_work_support_withdraws_after_actual_input_change(store, field, value):
    reference, work = (str(UUID(int=i)) for i in (906, 907))
    source = store.tracks.upsert_track('supported', 'A song', 'Artist', 'Album', 200, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='artist-supported',
        album_browse_id='album-supported')
    store.tracks.upsert_track('supported-peer', 'A song (Live)', 'Other Artist', 'Live Album', 210, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='artist-peer',
        album_browse_id='album-peer')
    recording = store.tracks.catalog_subject(source)['recording_id']
    with store.conn.atomic():
        store.conn.execute('''
            INSERT INTO recording_identifiers(recording_id,scheme,entity_type,value,source,
                                              input_video_id,status)
            VALUES (?,'musicbrainz','recording',?,'musicbrainz','supported','candidate')
        ''', (recording, reference))
    subject = store.tracks.next_catalog_work_subject(30)
    payload = {'id': reference, 'title': 'A song', 'length': 200000,
               'artist-credit': [{'name': 'Artist', 'artist': {'name': 'Artist'}}],
               'releases': [{'title': 'Album'}],
               'relations': _provider_payload(reference, work)['relations']}
    candidate = catalog_work_grooming.musicbrainz.album_work_candidate(
        reference, payload, subject['references'][0]['sources'])
    candidate['candidate_recording_references'] = [reference]
    assert store.tracks.finish_catalog_work_subject(subject, candidate, 30)
    accepted = store.conn.execute(f'''SELECT l.work_id,l.status FROM recording_relationships l
        WHERE l.recording_id=? AND l.kind='performance_of'
          AND {recording_relationships.CURRENT}''', (recording,)).fetchone()
    assert accepted['status'] == 'accepted'
    key = store.tracks.catalog_subject(source)['identity_key']
    assert f'work:{accepted["work_id"]}' in store.tracks.version_policy()['confirmed_memberships'][key]

    with store.conn.atomic():
        if field == 'extra_reference':
            store.conn.execute('''
                INSERT INTO recording_identifiers(recording_id,scheme,entity_type,value,source,
                                                  input_video_id,status)
                VALUES (?,'musicbrainz','recording',?,'musicbrainz','supported','candidate')
            ''', (recording, value))
        elif field in ('reference', 'reference_status'):
            column = 'value' if field == 'reference' else 'status'
            store.conn.execute(f'''UPDATE recording_identifiers SET {column}=?
                WHERE recording_id=? AND entity_type='recording' ''', (value, recording))
        else:
            store.conn.execute(f'UPDATE track_sources SET {field}=? WHERE id=?', (value, source))
    store.tracks.groom_catalog_batch(31)
    head = store.conn.execute(f'''SELECT l.status FROM recording_relationships l
        WHERE l.recording_id=? AND l.kind='performance_of'
          AND {recording_relationships.CURRENT}''', (recording,)).fetchone()
    assert head['status'] == 'withdrawn'
    assert key not in store.tracks.version_policy()['confirmed_memberships']


def test_provider_work_groomer_retries_input_changed_during_lookup(store):
    reference = str(UUID(int=906))
    source = store.tracks.upsert_track('changing', 'A song', 'Artist', 'First album', 200, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='artist-changing',
        album_browse_id='album-changing')
    store.tracks.upsert_track('changing-peer', 'A song (Live)', 'Other Artist', 'Live album', 210, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='artist-peer',
        album_browse_id='album-peer')
    recording = store.tracks.catalog_subject(source)['recording_id']
    with store.conn.atomic():
        store.conn.execute('''
            INSERT INTO recording_identifiers(recording_id,scheme,entity_type,value,source,
                                              input_video_id,status)
            VALUES (?,'musicbrainz','recording',?,'musicbrainz','changing','candidate')
        ''', (recording, reference))
    before = store.tracks.next_catalog_work_subject(30)
    with store.conn.atomic():
        store.conn.execute("UPDATE track_sources SET album='Second album' WHERE video_id='changing'")
    store.tracks.finish_catalog_work_subject(before, None, 30)
    after = store.tracks.next_catalog_work_subject(31)
    assert after['recording_id'] == recording
    assert after != before


def test_reviewed_catalog_import_preserves_sources_and_manual_splits(store):
    rollout = runpy.run_path(str(Path(__file__).parents[1] / 'scripts' / 'catalog-version-groups.py'))
    original = _add(store, 'original', 'One song', 'Artist')
    _add(store, 'remix', 'One song (Club Remix)', 'Artist')
    _add(store, 'edit', 'One song (Edit)', 'Artist')
    account = store.accounts.upsert_account('Main', None, True)
    playlist = store.playlists.upsert_playlist(account, 'saved', 'Saved', 1, '', 1)
    store.playlists.set_playlist_tracks(playlist, [original['id']])

    candidates = {pair['version']['video_id']: pair for pair in version_group_rollout.audit(store._db_path)}
    assert set(candidates) == {'remix', 'edit'}
    with pytest.raises(ValueError, match='relationship'):
        list(rollout['reviewed_links']({'links': [candidates['remix']]}))
    links = list(rollout['reviewed_links']({'links': [
        {**candidates['remix'], 'kind': 'remix_of', 'evidence': 'Release credits https://example.com/release'},
        {**candidates['edit'], 'version': {**candidates['edit']['version'], 'duration_s': 120},
         'kind': 'edit_of', 'evidence': 'Single credits https://example.com/single'},
    ]}))
    before = {video: store.tracks.track_detail(video) for video in ('original', 'remix', 'edit')}

    def apply(now):
        return [row['status'] for row in store.tracks.import_catalog_version_links(links, now=now)]

    assert apply(30) == ['linked', 'source changed']
    assert apply(31) == ['already grouped', 'source changed']
    assert {video: store.tracks.track_detail(video) for video in before} == before
    assert store.playlists.get_playlist_track_ids(playlist) == [original['id']]
    assert [row['version']['video_id'] for row in version_group_rollout.audit(store._db_path)] == ['edit']
    decision = store.tracks.recording_relationships('remix')['relationships']
    group = next(row['id'] for row in decision if row['kind'] == 'version_group')
    _edit(store, 'remix', 'split', relationship=group)
    assert apply(32) == ['existing decision needs review', 'source changed']
    policy = store.tracks.version_policy()
    assert VersionSelection(policy, existing=[original['identity_key']]).permits(before['remix']['identity_key'])


def test_sixteen_watchtower_recordings_keep_sources_and_share_one_generated_slot(store):
    account = store.accounts.upsert_account('Main', None, True)
    tracks, ids, keys = [], [], []
    performances = ('Studio', 'Isle of Wight', 'Budokan', 'MTV Unplugged')
    for i in range(16):
        video = f'watchtower-{i}'
        title = f'All Along the Watchtower ({performances[i]})' if i < 4 else 'All Along the Watchtower'
        artist = 'Bob Dylan' if i < 4 else f'Cover artist {i}'
        subject = _add(store, video, title, artist)
        ids.append(subject['id'])
        keys.append(subject['identity_key'])
        tracks.append(dict(video_id=video, title=title, artist=artist, album=video, thumbnail=None, duration=200))
        if i == 0:
            _edit(store, video, kind='performance_of', title='All Along the Watchtower')
            work = store.tracks.recording_relationships(video)['works'][0]['id']
        else:
            _edit(store, video, kind='performance_of', work_id=work)
    assert len(set(keys)) == 16
    assert len(set(ids)) == 16
    assert len({row['artist'] for row in tracks}) == 13
    playlist = store.playlists.upsert_playlist(account, 'existing', 'My versions', 16, '', 1)
    store.playlists.set_playlist_tracks(playlist, ids)

    new_subject = _add(store, 'unrelated', 'All Along the Watchtower', 'Another songwriter')
    unrelated = new_subject['identity_key']
    metadata = dict(zip(keys, tracks, strict=True))
    metadata[unrelated] = dict(video_id='unrelated', title='All Along the Watchtower',
                               artist='Another songwriter', album='', thumbnail=None)
    ranked = [(key, 1 - i / 100) for i, key in enumerate([*keys, unrelated])]
    versions = store.tracks.version_policy()
    cluster, _ = ring({'k': 12}, ranked, metadata, {}, {}, {}, {}, version_policy=versions)
    assert [row['key'] for row in cluster['ring']] == [keys[0], unrelated]
    assert cluster['version_notice']
    cluster, _ = ring({'k': 12}, ranked, metadata, {}, {}, {}, {}, version_policy=versions,
                      occupied_keys=[keys[5]])
    assert [row['key'] for row in cluster['ring']] == [unrelated]

    client = FakeClient(catalog={row['video_id']: _track(row['video_id'], row['title'], row['artist'], row['duration'])
                                 for row in tracks})
    result = create_generated_playlist(store, 'One performance', tracks, client, now=25, account_id=account)
    assert [track['video_id'] for track in result['tracks']] == ['watchtower-0']
    assert result['excluded_versions'] == 15
    assert store.playlists.get_playlist_track_ids(playlist) == ids
    with closing(Store(store._db_path).conn) as reopened:
        from yt_playlist.repos.recording_versions import policy
        assert not VersionSelection(policy(reopened), existing=[keys[0]]).permits(keys[1])

    _edit(store, 'unrelated', kind='cover_of', other_video='watchtower-0')
    with pytest.raises(ActionInputError) as failure:
        create_generated_playlist(store, 'Old preview', [tracks[0], metadata[unrelated]], client,
            now=35, account_id=account, recipe={'version_policy': capture(versions)})
    assert failure.value.code == 'version_preview_changed'


def test_medley_memberships_reject_transitive_merges_and_allow_corrections(store):
    videos = ('original', 'remix', 'edit', 'second', 'second-remix', 'medley', 'sample', 'cover', 'second-cover')
    keys = {v: _add(store, v)['identity_key'] for v in videos}
    _edit(store, 'remix', kind='remix_of', other_video='original')
    _edit(store, 'edit', kind='edit_of', other_video='remix')
    _edit(store, 'second-remix', kind='remix_of', other_video='second')
    _edit(store, 'medley', kind='version_group', other_video='original')
    _edit(store, 'medley', kind='version_group', other_video='second')
    _edit(store, 'sample', kind='samples', other_video='original')
    for version, cover in (('original', 'cover'), ('second', 'second-cover')):
        _edit(store, version, kind='performance_of', title=version)
        work = next(row['id'] for row in store.tracks.recording_relationships(version)['works']
                    if row['title'] == version)
        _edit(store, cover, kind='performance_of', work_id=work)
        _edit(store, 'medley', kind='component_of', work_id=work)
    versions = store.tracks.version_policy()
    selection = VersionSelection(versions)
    assert selection.take(keys['original'])
    assert not selection.take(keys['remix'])
    assert not selection.take(keys['edit'])
    assert selection.take(keys['second'])
    assert not selection.take(keys['medley'])
    assert selection.take(keys['sample'])
    covers = VersionSelection(versions)
    assert covers.take(keys['cover'])
    assert not covers.permits(keys['medley'])
    assert covers.take(keys['second-cover'])
    assert not VersionSelection(versions, existing=[keys['second-cover']]).permits(keys['medley'])

    group = next(row for row in store.tracks.recording_relationships('edit')['relationships']
                 if row['kind'] == 'version_group')
    _edit(store, 'edit', 'split', relationship=group['id'])
    detail = store.tracks.recording_relationships('edit')
    assert VersionSelection(store.tracks.version_policy(), existing=[keys['original']]).permits(keys['edit'])
    _edit(store, 'edit', 'undo', batch=detail['undo_batches'][0])
    restored = store.tracks.version_policy()
    assert restored['confirmed_memberships'] == versions['confirmed_memberships']
    assert restored['membership_revision'] != versions['membership_revision']
    assert not store.tracks.preferred_playback_sources(['original', 'remix', 'edit'])


def test_completion_and_manual_add_recheck_the_remote_destination(store):
    account = store.accounts.upsert_account('Main', None, True)
    _add(store, 'original')
    _add(store, 'cover')
    _edit(store, 'cover', kind='cover_of', other_video='original')
    pid = store.playlists.upsert_playlist(account, 'target', 'Collection', 0, '', 1)
    original = _track('original', 'Song', 'Original artist', 200)
    cover = _track('cover', 'Song', 'Cover artist', 200)
    client = FakeClient(tracks={'target': [original]}, catalog={'cover': cover})
    posted = [{'videoId': 'cover', 'title': 'Song', 'artist': 'Cover artist', 'duration': 200}]

    for suggestion, code in ((True, 'version_destination_changed'), (False, 'version_conflict')):
        with pytest.raises(ActionInputError) as rejected:
            add_tracks_to_playlist(store, pid, posted, client, 25, suggestion=suggestion)
        assert rejected.value.code == code
    assert not client.added
    add_tracks_to_playlist(store, pid, posted, client, 25, allow_version_conflict=True)
    assert [row['videoId'] for row in client.get_playlist('target')['tracks']] == ['original', 'cover']
    assert store.tracks.version_policy()['confirmed_memberships']


def test_unmixed_playback_preference_requires_the_same_exact_recording(store):
    mixed = _add(store, 'mixed', 'Song', 'Artist')
    _add(store, 'album', 'Song album video', 'Artist')
    _add(store, 'remix', 'Song remix', 'Artist')
    _edit(store, 'remix', kind='remix_of', other_video='mixed')
    _edit(store, 'mixed', 'mix_context', mix_context='mixed')
    _edit(store, 'remix', 'mix_context', mix_context='unmixed')
    assert not store.tracks.preferred_playback_sources(['mixed'])
    store.tracks.associate_youtube_item('album', mixed['recording_id'], source='verified',
        evidence={'reason': 'Exact performance and mix verified'}, now=15, same_recording=True)
    _edit(store, 'album', 'mix_context', mix_context='unmixed')
    alternate = store.tracks.preferred_playback_sources(['mixed'])
    assert alternate['mixed']['video_id'] == 'album'
    assert not store.tracks.preferred_playback_sources(['album'])
    selected = store.recommendations.mix_playback_details([mixed['recording_id']])
    assert selected[mixed['recording_id']]['video_id'] == 'album'


def test_radio_refill_uses_persisted_scope_and_replenishes_blocked_direction(store):
    account = store.accounts.upsert_account('Main', None, True)
    original, cover, other = ({'video_id': v, 'key': _add(store, v)['identity_key']}
                             for v in ('original', 'cover', 'other'))
    _edit(store, 'cover', kind='cover_of', other_video='original')
    pid = store.playlists.upsert_playlist(account, 'resumed', 'Radio', 1, '', 1)
    candidates = Mock(blocked=set(), muted=set(), tuning={'theme': .5, 'energy': .5}, axes={})
    candidates.gap_pick.return_value = None
    candidates.next_track.return_value = other
    directions = SimpleNamespace(slots=[{'tracks': [cover]}], active=0, blocked=set(), continuation_excluded=set(),
                                 mix_position=lambda _: None)
    view = CandidateView(candidates, directions, (original,), frozenset(), frozenset(), pid)
    assert RadioPolicy(store, lambda: 25).next_track(view) == other
    assert 'cover' in candidates.next_track.call_args.kwargs['excluded']
    with closing(Store(store._db_path).conn) as conn:
        from yt_playlist.repos.recording_versions import policy
        assert policy(conn)['confirmed_memberships']
    assert RadioPolicy(store, lambda: 25).next_track(view) == other


def _provider_payload(recording, work_id, **relation):
    return {'id': recording, 'relations': [{'type-id': PERFORMANCE_RELATION, 'direction': 'forward',
        'work': {'id': work_id, 'title': 'Watchtower', 'relations': [
            {'type': 'writer', 'artist': {'name': 'Bob Dylan'}}]}, **relation}]}


def test_exact_provider_suggestions_track_precision_and_unresolved_coverage_separately():
    recording, other, work, conflicting = [str(UUID(int=i)) for i in range(1, 5)]
    whole = _provider_payload(recording, work)
    ambiguous = {'id': recording, 'relations': whole['relations'] +
                 _provider_payload(recording, conflicting)['relations']}
    labeled = [
        (whole, work),
        (_provider_payload(recording, work, attributes=['live']), work),
        (_provider_payload(recording, work, attributes=['cover']), work),
        (_provider_payload(recording, work, attributes=['partial']), None),
        (_provider_payload(recording, work, attributes=['medley']), None),
        (_provider_payload(recording, work, attributes=[{}]), None),
        (_provider_payload(recording, work, work='unresolved'), None),
        (_provider_payload(recording, work, work={'id': work, 'title': 'x' * 501}), None),
        (_provider_payload(recording, work, direction='backward'), None),
        (_provider_payload(recording, work, **{'type-id': 'sample'}), None),
        (_provider_payload(other, work), None),
        (ambiguous, None),
        ({'id': recording}, None),
    ]
    matched, correct, unresolved = 0, 0, 0
    for payload, expected in labeled:
        if candidate := work_candidate(recording, payload):
            matched += 1
            correct += candidate['work_reference'] == expected
            assert candidate['writers'][0]['name'] == 'Bob Dylan'
        else:
            unresolved += 1
    assert (correct, matched) == (3, 3)
    assert (unresolved, len(labeled)) == (10, 13)


def test_provider_rejections_survive_refresh_and_local_confirmation_works_offline(store):
    subject = _add(store, 'performance')
    other = _add(store, 'cover')
    recording, work = [str(UUID(int=i)) for i in (1, 2)]
    candidate = work_candidate(recording, _provider_payload(recording, work))
    options = dict(reference=recording, candidate=candidate, expected_recording=subject['recording_id'])
    _edit(store, 'performance', 'confirm_musicbrainz_recording', **options)
    detail = store.tracks.recording_relationships('performance')
    assert detail['relationships'][0]['status'] == 'candidate'
    assert not store.tracks.version_policy()['confirmed_memberships']
    _edit(store, 'performance', 'reject', relationship=detail['relationships'][0]['id'])
    _edit(store, 'performance', 'confirm_musicbrainz_recording', **options)
    with closing(Store(store._db_path).conn) as conn:
        from yt_playlist.repos.recording_relationships import detail as relationship_detail
        refreshed = relationship_detail(conn, 'performance')
        assert refreshed['relationships'][0]['status'] == 'rejected'
        assert type(refreshed['works'][0]['id']) is int
    _edit(store, 'performance', 'undo', batch=refreshed['undo_batches'][0])
    suggestion = store.tracks.recording_relationships('performance')['relationships'][0]
    _edit(store, 'performance', 'accept', relationship=suggestion['id'])
    _edit(store, 'cover', kind='performance_of', scheme='musicbrainz', work_reference=work)
    versions = store.tracks.version_policy()['confirmed_memberships']
    assert versions[other['identity_key']] == versions[subject['identity_key']]


def test_exact_confirmation_preserves_a_video_with_conflicting_provider_evidence(store):
    first = _add(store, 'first-video')
    second = _add(store, 'second-video')
    reference = str(UUID(int=1))
    options = dict(reference=reference, candidate=None)
    _edit(store, 'first-video', 'confirm_musicbrainz_recording', expected_recording=first['recording_id'], **options)
    with store.conn:
        store.conn.execute('''
            INSERT INTO recording_identifiers(recording_id,scheme,entity_type,value,source,input_video_id,status)
            VALUES (?,'musicbrainz','recording',?,'musicbrainz','second-video','conflicting')
        ''', (second['recording_id'], str(UUID(int=2))))
    with pytest.raises(ValueError, match='An existing recording reference conflicts'):
        _edit(store, 'second-video', 'confirm_musicbrainz_recording', expected_recording=second['recording_id'], **options)

    assert store.tracks.recording_relationships('first-video')['musicbrainz_recordings'] == {reference}
    assert not store.tracks.recording_relationships('second-video')['musicbrainz_recordings']
    assert store.tracks.track_detail('second-video')['recording_id'] == second['recording_id']
    assert [row['video_id'] for row in store.tracks.musicbrainz_sources(reference, None)] == ['first-video']


def test_musicbrainz_review_rolls_back_with_interrupted_shared_correction(store, monkeypatch):
    first = _add(store, 'review-first')
    second = _add(store, 'review-second')
    reference = str(UUID(int=901))
    _edit(store, 'review-first', 'confirm_musicbrainz_recording', reference=reference,
          expected_recording=first['recording_id'])
    original = store.tracks.track_detail('review-second')['recording_id']

    with monkeypatch.context() as patch:
        patch.setattr(store.rec_model, 'reassociate_rating_feedback',
                      lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError('interrupted correction')))
        with pytest.raises(RuntimeError, match='interrupted correction'):
            _edit(store, 'review-second', 'confirm_musicbrainz_recording', reference=reference,
                  expected_recording=second['recording_id'])

    assert store.tracks.track_detail('review-second')['recording_id'] == original
    assert not store.conn.execute(
        "SELECT 1 FROM recording_identifiers WHERE input_video_id='review-second'").fetchone()
    assert not store.conn.execute(
        "SELECT 1 FROM track_sources WHERE video_id='review-second' AND association_work_id IS NOT NULL").fetchone()

    _edit(store, 'review-second', 'confirm_musicbrainz_recording', reference=reference,
          expected_recording=second['recording_id'])
    assert store.tracks.track_detail('review-second')['recording_id'] == first['recording_id']
    assert store.tracks.recording_relationships('review-second')['musicbrainz_recordings'] == {reference}
