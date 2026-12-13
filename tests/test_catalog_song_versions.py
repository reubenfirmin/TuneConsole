"""Official YouTube variant evidence identifies songs without exact merges."""
import json
from contextlib import closing
from threading import Event, Thread
import pytest

from tests.store_fixture_support import file_consumer_store as store  # noqa: F401
from yt_playlist.repos import catalog_artist_evidence, catalog_grooming, recording_relationships, worker_settings
from yt_playlist.composition.store import Store
from yt_playlist.util.version_policy import VersionSelection


def official(store, video, title, *, artist_id='artist', album=None, duration=200,
             video_type='MUSIC_VIDEO_TYPE_ATV', library=True):
    entry = store.tracks.upsert_track(video, title, 'Artist', album or video, duration, True,
        video_type=video_type, artist_browse_id=artist_id, album_browse_id='release-' + video,
        library=library)
    return store.tracks.catalog_subject(entry)


def sweep(store, now=100):
    for _ in range(20):
        store.tracks.groom_catalog_batch(now)
        if catalog_grooming._state(store.conn).get('next_at', 0) > now:
            return
    pytest.fail('Grooming failed to finish the small fixture')


def grouped(store, first, second):
    keys = {row['id']: row['identity_key'] for row in store.conn.execute('SELECT id,identity_key FROM recordings')}
    policy = store.tracks.version_policy()
    return not VersionSelection(policy, existing=[keys[first['recording_id']]]).permits(keys[second['recording_id']])


@pytest.mark.parametrize('lookup_name', ['_official_album_track_groups', '_unsupported_album_works'])
def test_relationship_preparation_leaves_the_serving_writer_available(store, monkeypatch, lookup_name):
    monkeypatch.setattr(catalog_grooming, 'BATCH_SIZE', 2)
    first = official(store, 'version', 'Song (Mixed)')
    second = official(store, 'original', 'Song')
    lookup = getattr(catalog_grooming, lookup_name)
    acquired = Event()

    def prepare(conn, recordings, **kwargs):
        assert conn is not store.conn

        def probe():
            if store._lock.acquire(blocking=False):
                acquired.set()
                store._lock.release()

        thread = Thread(target=probe)
        thread.start()
        thread.join(timeout=1)
        assert acquired.is_set()
        return lookup(conn, recordings, **kwargs)

    monkeypatch.setattr(catalog_grooming, lookup_name, prepare)
    assert store.tracks.groom_catalog_batch(100)
    assert grouped(store, first, second)
    assert catalog_grooming._state(store.conn)['version_cursor'] == second['recording_id']


def test_completed_song_matching_publishes_then_next_sweep_reconciles_new_evidence(store, monkeypatch):
    monkeypatch.setattr(catalog_grooming, 'BATCH_SIZE', 2)
    first = official(store, 'version', 'Song (Mixed)')
    second = official(store, 'original', 'Song')
    lookup = catalog_grooming._official_album_track_groups

    def changed(conn, recordings, **kwargs):
        groups = lookup(conn, recordings, **kwargs)
        with store._lock, store.conn.atomic():
            store.conn.execute('UPDATE track_sources SET orig_title=? WHERE id=?',
                               ('Another song', second['id']))
        return groups

    monkeypatch.setattr(catalog_grooming, '_official_album_track_groups', changed)
    assert store.tracks.groom_catalog_batch(100)
    assert catalog_grooming._state(store.conn)['version_cursor'] == second['recording_id']
    assert grouped(store, first, second)

    monkeypatch.setattr(catalog_grooming, '_official_album_track_groups', lookup)
    sweep(store, 100)
    sweep(store, 100 + catalog_grooming.REVISIT_SECONDS)
    assert not grouped(store, first, second)
    assert store.conn.execute('SELECT orig_title FROM track_sources WHERE id=?',
                              (second['id'],)).fetchone()[0] == 'Another song'


def test_unchanged_grooming_preserves_history_but_real_source_change_refreshes_it(store):
    first = official(store, 'version', 'Song (Mixed)')
    second = official(store, 'original', 'Song')
    sweep(store)
    assert grouped(store, first, second)

    def history():
        return [dict(row) for row in store.conn.execute('''
            SELECT * FROM recording_relationships WHERE source='youtube_album_track' ORDER BY id
        ''')]

    initial = history()
    revision = worker_settings.read(store.conn, recording_relationships.REVISION)
    now = 100 + catalog_grooming.REVISIT_SECONDS
    assert not store.tracks.groom_catalog_batch(now)
    assert history() == initial
    assert worker_settings.read(store.conn, recording_relationships.REVISION) == revision

    # Duration is evidence, but does not define the underlying song. Refresh
    # both members' provenance while keeping their recording and group IDs.
    with store.conn.atomic():
        store.conn.execute('UPDATE track_sources SET duration_s=201 WHERE id=?', (first['id'],))
    assert store.tracks.groom_catalog_batch(now + catalog_grooming.REVISIT_SECONDS)
    refreshed = history()
    assert len(refreshed) == len(initial)
    assert [row['id'] for row in refreshed] == [row['id'] for row in initial]
    assert {row['version_group_id'] for row in refreshed} == {row['version_group_id'] for row in initial}
    assert grouped(store, first, second)
    for row in refreshed:
        evidence = recording_relationships.relationship_evidence(store.conn, row['recording_id'], row['id'])
        assert next(source for source in evidence['sources'] if source['video_id'] == 'version')['duration_s'] == 201
    assert worker_settings.read(store.conn, recording_relationships.REVISION) != revision
    assert not store.tracks.groom_catalog_batch(now + 2 * catalog_grooming.REVISIT_SECONDS)
    assert history() == refreshed


@pytest.mark.parametrize('title', ['Song (Mixed)', 'Song (Unmixed)', 'Song (Extended Mix)',
                                  'Song (Producer Remix)', 'Song - Radio Edit', 'Song (Live at Venue)',
                                  'Song (Acoustic Version)', 'Song (2020 Remaster)'])
def test_official_variants_span_releases_and_lengths_without_musicbrainz(store, title):
    mixed = official(store, 'version', title, duration=113)
    # A missing scalar ID may use this video's provider-backed credit. Do
    # not identify its artist by borrowing the other version's displayed name.
    store.metadata_choices.select(mixed['id'], 'artist_browse_id', None, 'youtube')
    standalone = official(store, 'original', 'Song', duration=399)
    assert mixed['recording_id'] != standalone['recording_id']
    with store.conn.atomic():
        # An installed worker with a completed earlier matcher runs the new one
        # immediately and retains its existing source high-water mark.
        worker_settings.save(store.conn, catalog_grooming.STATE,
                             '{"album_done":true,"next_at":10000,"source_cursor":1}')
    assert store.tracks.catalog_groom_due(100)
    store.tracks.groom_catalog_batch(100)
    assert catalog_grooming._state(store.conn)['source_cursor'] == 1
    assert grouped(store, mixed, standalone)
    assert not store.conn.execute("SELECT 1 FROM recording_identifiers WHERE scheme='musicbrainz'").fetchone()
    assert store.tracks.catalog_subject(mixed['id'])['recording_id'] == mixed['recording_id']
    assert store.tracks.catalog_subject(standalone['id'])['recording_id'] == standalone['recording_id']


@pytest.mark.parametrize('album', ['Definitely Maybe (Deluxe Edition Remastered)',
                                  'An unrelated compilation (2014 Remaster)',
                                  'A live collection - Live at Wembley'])
def test_release_version_labels_connect_bare_titles_across_albums(store, album):
    original = official(store, 'original', 'Columbia', album='Definitely Maybe', duration=378)
    version = official(store, 'version', 'Columbia', album=album, duration=377)
    before = [tuple(row) for row in store.conn.execute(
        'SELECT id,recording_id,video_id FROM track_sources ORDER BY id')]
    sweep(store)
    assert grouped(store, original, version)
    assert original['recording_id'] != version['recording_id']
    assert [tuple(row) for row in store.conn.execute(
        'SELECT id,recording_id,video_id FROM track_sources ORDER BY id')] == before
    detail = store.tracks.recording_relationships('original')
    assert {row['id'] for members in detail['group_members'].values() for row in members} == {
        version['recording_id']}
    evidence = next(row['evidence'] for row in detail['relationships']
                    if row['kind'] == 'version_group' and row['status'] == 'accepted')
    assert evidence['matching_evidence'] == 'explicit_version_label'
    assert next(row for row in evidence['sources'] if row['video_id'] == 'version')['version_labels'] == ['album']
    assert not store.conn.execute("SELECT 1 FROM recording_identifiers WHERE scheme='musicbrainz'").fetchone()


@pytest.mark.parametrize('album', ['Mixed Emotions', 'Live Forever',
                                  'Album (Theme from Live Forever)', 'Album (Part II)', 'Album (Deluxe Edition)'])
def test_incidental_album_words_do_not_supply_version_evidence(store, album):
    original = official(store, 'original', 'Song', album='Original album', duration=200)
    other = official(store, 'other', 'Song', album=album, duration=350)
    sweep(store)
    assert not grouped(store, original, other)


def test_same_provider_backed_performer_can_use_different_display_credit(store):
    mixed = official(store, 'variant', 'Song (Mixed)', artist_id='artist')
    original = official(store, 'original', 'Song', artist_id='artist')
    with store.conn.atomic():
        store.conn.execute("UPDATE entry_artists SET credit='A. Artist' WHERE entry_id=?", (mixed['id'],))
    assert not current_youtube_members(store)
    credits = list(store.conn.execute('SELECT entry_id,artist_id,credit FROM entry_artists '
                                      'WHERE entry_id IN (?,?) ORDER BY entry_id',
                                      (mixed['id'], original['id'])))
    assert len(credits) == 2 and credits[0]['artist_id'] == credits[1]['artist_id']
    assert credits[0]['credit'] != credits[1]['credit']
    assert (catalog_artist_evidence.candidate_name(credits[0]['credit']) !=
            catalog_artist_evidence.candidate_name(credits[1]['credit']))
    sources = catalog_artist_evidence.source_credits(store.conn, [mixed['id'], original['id']])
    assert sources[mixed['id']][0]['credit'] != sources[original['id']][0]['credit']
    sweep(store)
    sources = catalog_artist_evidence.source_credits(store.conn, [mixed['id'], original['id']])
    assert sources[mixed['id']][0]['credit'] != sources[original['id']][0]['credit']
    assert mixed['recording_id'] != original['recording_id']
    assert current_youtube_members(store) == {mixed['recording_id'], original['recording_id']}
    assert grouped(store, mixed, original)


@pytest.mark.parametrize('case', ['bare-name', 'conflicting-artist', 'no-artist', 'unofficial',
                                 'different-part', 'outside-scope', 'corrected-release', 'live-medley',
                                 'named-theme', 'corrected-title'])
def test_name_similarity_or_incomplete_or_conflicting_evidence_cannot_link(store, case):
    version = official(store, 'version', 'Song' if case == 'bare-name' else
                       'Song (Live Medley)' if case == 'live-medley' else
                       'Song (Theme from Live Forever)' if case == 'named-theme' else 'Song (Mixed)',
                       artist_id=None if case == 'no-artist' else 'artist',
                       duration=113 if case == 'bare-name' else 200,
                       video_type='MUSIC_VIDEO_TYPE_UGC' if case == 'unofficial' else 'MUSIC_VIDEO_TYPE_ATV',
                       library=case != 'outside-scope')
    original = official(store, 'original', 'Song (Part II)' if case == 'different-part' else 'Song',
                        artist_id='other-artist' if case == 'conflicting-artist' else
                                  None if case == 'no-artist' else 'artist')
    if case == 'corrected-release':
        store.metadata_choices.choose(version['id'], 'album', 'Corrected release')
    if case == 'corrected-title':
        store.metadata_choices.choose(version['id'], 'title', 'A different composition')
    sweep(store)
    assert not grouped(store, version, original)


def test_provider_changes_withdraw_links_and_manual_split_survives_new_matcher(store):
    first = official(store, 'version', 'Song (Mixed)', album='Album', duration=200)
    second = official(store, 'original', 'Song (Mixed)', album='Album', duration=200)
    sweep(store)
    relationships = store.tracks.recording_relationships('version')['relationships']
    accepted = [row for row in relationships if row['kind'] == 'version_group' and row['status'] == 'accepted']
    assert len(accepted) == 1
    store.tracks.edit_recording_relationships('version', 'split', relationship=accepted[0]['id'], now=110)
    assert not grouped(store, first, second)
    sweep(store, 100 + catalog_grooming.REVISIT_SECONDS)
    assert not grouped(store, first, second)
    decision = store.tracks.recording_relationships('version')['undo_batches'][0]
    store.tracks.edit_recording_relationships('version', 'undo', batch=decision, now=120)
    assert grouped(store, first, second)
    with store.conn.atomic():
        store.conn.execute("UPDATE track_sources SET orig_title='Different (Mixed)' WHERE video_id='version'")
    sweep(store, 100 + 2 * catalog_grooming.REVISIT_SECONDS)
    assert not grouped(store, first, second)


def test_split_on_duration_evidence_cannot_be_bypassed_by_version_labels(store):
    first = official(store, 'one', 'Song', album='Album')
    second = official(store, 'two', 'Song', album='Album')
    sweep(store)
    relationship = next(row for row in store.tracks.recording_relationships('one')['relationships']
                        if row['kind'] == 'version_group' and row['status'] == 'accepted')
    store.tracks.edit_recording_relationships('one', 'split', relationship=relationship['id'], now=110)
    with store.conn.atomic():
        store.conn.execute("UPDATE track_sources SET orig_title='Song (Mixed)' WHERE video_id='one'")
    sweep(store, 100 + catalog_grooming.REVISIT_SECONDS)
    assert not grouped(store, first, second)


@pytest.mark.parametrize('split', [False, True])
def test_prior_album_groups_are_replaced_while_preserving_listener_splits(store, split):
    first = official(store, 'first', 'Song', album='Original album')
    second = official(store, 'second', 'Song', album='Compilation')
    with store.conn.atomic():
        for subject in (first, second):
            recording_relationships._add(store.conn, subject['recording_id'], 'version_group',
                'version_group_id', 'youtube-album-track:prior', 'accepted',
                {'source': 'YouTube official album track'}, 'prior-' + str(subject['id']), 10,
                source='youtube_album_track', matcher_version='official-album-track-v1')
    if split:
        relationship = next(row['id'] for row in store.tracks.recording_relationships('first')['relationships']
                            if row['kind'] == 'version_group')
        store.tracks.edit_recording_relationships('first', 'split', relationship=relationship, now=20)
    sweep(store)
    assert grouped(store, first, second) is not split
    active = [row['version_group_id'] for row in store.tracks.recording_relationships('first')['relationships']
              if row['kind'] == 'version_group' and row['status'] == 'accepted']
    assert 'youtube-album-track:prior' not in active
    if not split:
        assert len(active) == 1 and active[0].startswith('youtube-song-version:')


def test_provider_release_updates_refresh_evidence_without_merging_versions(store):
    first = official(store, 'version', 'Song (Mixed)')
    second = official(store, 'original', 'Song')
    sweep(store)
    with store.conn.atomic():
        store.conn.execute("UPDATE track_sources SET album='New release' WHERE video_id='version'")
    sweep(store, 100 + catalog_grooming.REVISIT_SECONDS)
    assert grouped(store, first, second)
    rel_id, = store.conn.execute('''
        SELECT l.id FROM recording_relationships l
        LEFT JOIN recording_relationships next ON next.previous_id=l.id
        WHERE l.recording_id=? AND l.source='youtube_album_track'
          AND l.status='accepted' AND next.id IS NULL
    ''', (first['recording_id'],)).fetchone()
    evidence = recording_relationships.relationship_evidence(store.conn, first['recording_id'], rel_id)
    assert any(source['video_id'] == 'version' and source['album'] == 'New release'
               for source in evidence['sources'])


def current_youtube_members(store):
    return {row[0] for row in store.conn.execute('''
        SELECT l.recording_id FROM recording_relationships l
        LEFT JOIN recording_relationships next ON next.previous_id=l.id
        WHERE l.kind='version_group' AND l.source='youtube_album_track'
          AND l.status='accepted' AND next.id IS NULL
    ''')}


def test_version_batches_resume_after_restart_and_bound_update_withdrawals(store, monkeypatch):
    monkeypatch.setattr(catalog_grooming, 'BATCH_SIZE', 1)
    first = official(store, 'first', 'Song (Mixed)')
    second = official(store, 'second', 'Song')
    third = official(store, 'third', 'Another song (Live)')
    fourth = official(store, 'fourth', 'Another song')
    store.tracks.groom_catalog_batch(100)
    assert current_youtube_members(store) == {first['recording_id']}
    state = catalog_grooming._state(store.conn)
    assert state['version_cursor'] == first['recording_id']
    assert not state['song_versions_done']
    # The next process resumes the version cursor, not a new full-catalog pass.
    with closing(Store(store._db_path).conn) as restarted:
        with restarted.atomic():
            batch = catalog_grooming.prepare_batch(restarted, 100)
            catalog_grooming.groom_batch(restarted, 100, batch)
        assert catalog_grooming._state(restarted)['version_cursor'] == second['recording_id']
    assert current_youtube_members(store) == {first['recording_id'], second['recording_id']}
    sweep(store)
    assert grouped(store, first, second)
    assert grouped(store, third, fourth)
    with store.conn.atomic():
        store.conn.execute("UPDATE track_sources SET video_type='MUSIC_VIDEO_TYPE_UGC'")
    store.tracks.groom_catalog_batch(100 + catalog_grooming.REVISIT_SECONDS)
    assert current_youtube_members(store) == {
        second['recording_id'], third['recording_id'], fourth['recording_id']}
    with closing(Store(store._db_path).conn) as restarted:
        with restarted.atomic():
            now = 100 + catalog_grooming.REVISIT_SECONDS
            batch = catalog_grooming.prepare_batch(restarted, now)
            catalog_grooming.groom_batch(restarted, now, batch)
        assert catalog_grooming._state(restarted)['version_cursor'] == second['recording_id']
    assert current_youtube_members(store) == {third['recording_id'], fourth['recording_id']}
    sweep(store, 100 + catalog_grooming.REVISIT_SECONDS)
    assert not current_youtube_members(store)


def test_older_completed_sweep_starts_bounded_version_pass_immediately(store, monkeypatch):
    monkeypatch.setattr(catalog_grooming, 'BATCH_SIZE', 1)
    first = official(store, 'first', 'Song (Mixed)')
    second = official(store, 'second', 'Song')
    with store.conn.atomic():
        worker_settings.save(store.conn, catalog_grooming.STATE, json.dumps({
            'next_at': 10000, 'album_done': True, 'source_cursor': 99, 'recording_cursor': 99}))
    store.tracks.groom_catalog_batch(100)
    state = catalog_grooming._state(store.conn)
    assert state['source_cursor'] == state['recording_cursor'] == 99
    assert state['version_cursor'] == first['recording_id']
    assert not state['song_versions_done']
    assert current_youtube_members(store) == {first['recording_id']}
    with closing(Store(store._db_path).conn) as restarted:
        with restarted.atomic():
            batch = catalog_grooming.prepare_batch(restarted, 100)
            catalog_grooming.groom_batch(restarted, 100, batch)
    assert grouped(store, first, second)
    store.tracks.groom_catalog_batch(100)
    assert not store.tracks.catalog_groom_due(100)


def test_later_batch_homonym_does_not_veto_supported_pair_across_restart(store, monkeypatch):
    monkeypatch.setattr(catalog_grooming, 'BATCH_SIZE', 1)
    first = official(store, 'first', 'Song (Mixed)')
    second = official(store, 'second', 'Song')
    homonym = official(store, 'conflicting', 'Song (Remix)', artist_id='other-artist')
    store.tracks.groom_catalog_batch(100)
    assert current_youtube_members(store) == {first['recording_id']}
    with closing(Store(store._db_path).conn) as restarted:
        with restarted.atomic():
            batch = catalog_grooming.prepare_batch(restarted, 100)
            catalog_grooming.groom_batch(restarted, 100, batch)
    assert current_youtube_members(store) == {first['recording_id'], second['recording_id']}
    sweep(store)
    assert grouped(store, first, second)
    assert not grouped(store, first, homonym)
    assert not grouped(store, second, homonym)


def test_family_lookup_keeps_exact_unicode_credit_and_title_boundary(store, monkeypatch):
    monkeypatch.setattr(catalog_grooming, 'BATCH_SIZE', 1)
    first = official(store, 'first', 'Song (Mixed)')
    second = official(store, 'second', 'Song')
    with store.conn.atomic():
        store.conn.execute("UPDATE track_sources SET orig_artist='BÖHMER' WHERE video_id='first'")
        store.conn.execute("UPDATE track_sources SET orig_artist=' böhmer ' WHERE video_id='second'")
    sweep(store)
    assert grouped(store, first, second)
