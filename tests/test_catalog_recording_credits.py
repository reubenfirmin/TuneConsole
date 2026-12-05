"""An exact recording can reconcile its sources' unresolved performer credits."""
import pytest

from tests.store_fixture_support import file_consumer_store as store  # noqa: F401
from tests.test_catalog_song_versions import grouped, official, sweep
from yt_playlist.rec import catalog_source_grooming


def copies(store):
    entry = store.tracks.upsert_track('mixed', 'Song (Mixed)', 'Artist', 'Mixed album', 180, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', album_browse_id='release-mixed', credits=[{'name': 'Artist'}])
    mixed = store.tracks.catalog_subject(entry)
    original = official(store, 'original', 'Song', artist_id='verified', duration=300)
    exact = official(store, 'exact-copy', 'Song (Mixed)', artist_id='verified', duration=180,
                     video_type='MUSIC_VIDEO_TYPE_OMV')
    with store.conn.atomic():
        store.conn.execute('UPDATE track_sources SET recording_id=? WHERE id=?',
                           (mixed['recording_id'], exact['id']))
    return mixed, original, exact


def test_exact_recording_credit_repairs_unidentified_source_and_versions(store):
    mixed, original, _ = copies(store)
    sweep(store)
    before = [tuple(row) for row in store.conn.execute('SELECT * FROM track_sources ORDER BY id')]
    assert not grouped(store, mixed, original)
    subject = store.tracks.catalog_source_subject(mixed['id'])
    assert subject['recording_credit']
    assert catalog_source_grooming.run_one(store, 101, {})
    assert store.artists.track_credits(mixed['id'])[0]['artist_id'] == \
        store.artists.repository.provider_id('youtube', 'verified')
    sweep(store, 102)
    assert grouped(store, mixed, original)
    assert [tuple(row) for row in store.conn.execute('SELECT * FROM track_sources ORDER BY id')] == before
    # The raw unidentified provider capture survives reconciliation.
    captures = store.conn.execute("SELECT count(*) FROM artist_credit_observations "
                                  "WHERE entry_id=? AND source='youtube'", (mixed['id'],)).fetchone()[0]
    assert captures == 1
    # A normal import can refresh the source without repeating its provider ID.
    # The attributed recovery still resolves its original unidentified capture.
    store.tracks.upsert_track('mixed', 'Song (Mixed)', 'Artist', 'Mixed album', 180, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', album_browse_id='release-mixed')
    sweep(store, 102 + 3600)
    assert grouped(store, mixed, original)


@pytest.mark.parametrize('case', ['different-recording', 'identified-homonym', 'missing-collaborator',
                                 'conflicting-peer', 'corrected-artist'])
def test_recording_credit_repair_requires_complete_unambiguous_exact_evidence(store, case):
    mixed, original, exact = copies(store)
    if case == 'different-recording':
        with store.conn.atomic():
            store.conn.execute('UPDATE track_sources SET recording_id=? WHERE id=?',
                               (original['recording_id'], exact['id']))
    elif case == 'identified-homonym':
        store.artists.observe(mixed['id'], 'Artist', [{'name': 'Artist', 'id': 'different-artist'}])
    elif case == 'missing-collaborator':
        store.artists.observe(mixed['id'], 'Artist & Guest', [{'name': 'Artist'}, {'name': 'Guest'}])
    elif case == 'conflicting-peer':
        other = official(store, 'conflicting-copy', 'Song (Mixed)', artist_id='different-artist')
        with store.conn.atomic():
            store.conn.execute('UPDATE track_sources SET recording_id=? WHERE id=?',
                               (mixed['recording_id'], other['id']))
    elif case == 'corrected-artist':
        store.metadata_choices.choose(mixed['id'], 'artist', 'My credited artist')
    before = store.artists.track_credits(mixed['id'])
    catalog_source_grooming.run_one(store, 100, {})
    assert store.artists.track_credits(mixed['id']) == before


def test_recording_credit_repairs_a_contextual_label_only_on_its_proven_recording(store):
    mixed, original, _ = copies(store)
    unknown = store.artists.track_credits(mixed['id'])[0]['artist_id']
    other = store.tracks.upsert_track('unidentified-other', 'Different Song', 'Artist',
                                     credits=[{'name': 'Artist'}])
    with store.artists.repository.transaction():
        store.artists.repository.mark_ambiguity(unknown)
    assert catalog_source_grooming.run_one(store, 100, {})
    assert store.artists.track_credits(mixed['id'])[0]['artist_id'] != unknown
    assert store.artists.track_credits(other)[0]['artist_id'] == unknown
    assert store.artists.repository.identity_inputs(unknown)['ambiguous']
    assert store.conn.execute('SELECT redirect_artist_id FROM artists WHERE id=?', (unknown,)).fetchone()[0] is None
    sweep(store)
    assert grouped(store, mixed, original)
