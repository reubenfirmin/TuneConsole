"""Completed catalog work survives new evidence and respects actual listener edits."""
import pytest

from tests.store_fixture_support import file_consumer_store as store  # noqa: F401
from tests.test_catalog_song_versions import grouped, official, sweep
from yt_playlist.repos import catalog_grooming, catalog_keys, worker_settings


@pytest.mark.parametrize('update', ['artist-credit', 'recording'])
def test_unrelated_artist_or_recording_update_keeps_the_batch(store, monkeypatch, update):
    first = official(store, 'version', 'Song (Mixed)')
    second = official(store, 'original', 'Song')
    unrelated = official(store, 'other', 'Other song', artist_id='other-artist')
    monkeypatch.setattr(catalog_grooming, 'BATCH_SIZE', 2)
    lookup = catalog_grooming._official_album_track_groups

    def prepare(conn, recordings, **kwargs):
        groups = lookup(conn, recordings, **kwargs)
        if update == 'artist-credit':
            store.artists.observe(unrelated['id'], 'Artist',
                                  [{'name': 'Artist', 'id': 'other-artist'}], now=101)
        else:
            with store.conn.atomic():
                store.conn.execute('UPDATE recordings SET title=? WHERE id=?',
                                   ('Other corrected song', unrelated['recording_id']))
        return groups

    monkeypatch.setattr(catalog_grooming, '_official_album_track_groups', prepare)
    assert store.tracks.groom_catalog_batch(100)
    assert catalog_grooming._state(store.conn)['version_cursor'] == second['recording_id']
    assert grouped(store, first, second)
    assert not grouped(store, first, unrelated)


@pytest.mark.parametrize('update', ['source-title', 'credit', 'scope', 'new-peer', 'split'])
def test_later_family_evidence_keeps_completed_work_but_listener_split_takes_precedence(store, monkeypatch, update):
    first = official(store, 'version', 'Song (Mixed)')
    second = official(store, 'original', 'Song')
    if update == 'split':
        sweep(store)
        with store.conn.atomic():
            worker_settings.save(store.conn, catalog_grooming.STATE, '{}')
        relationship = next(row for row in store.tracks.recording_relationships('original')['relationships']
                            if row['kind'] == 'version_group' and row['status'] == 'accepted')
    monkeypatch.setattr(catalog_grooming, 'BATCH_SIZE', 1)
    lookup = catalog_grooming._official_album_track_groups
    initial = catalog_grooming._state(store.conn)
    expected_relationships = []

    def prepare(conn, recordings, **kwargs):
        assert recordings == [first['recording_id']]
        groups = lookup(conn, recordings, **kwargs)
        with store.conn.atomic():
            if update == 'source-title':
                store.conn.execute('UPDATE track_sources SET orig_title=? WHERE id=?',
                                   ('Different song', second['id']))
            elif update == 'credit':
                store.conn.execute('UPDATE entry_artists SET credit=? WHERE entry_id=?',
                                   ('Corrected performing credit', second['id']))
            elif update == 'scope':
                store.conn.execute('UPDATE recordings SET has_saved_source=0 WHERE id=?',
                                   (second['recording_id'],))
                store.conn.execute('UPDATE track_sources SET library_origin=NULL,library_added_at=NULL WHERE id=?',
                                   (second['id'],))
        if update == 'new-peer':
            official(store, 'new-peer', 'Song (Live)')
        elif update == 'split':
            store.tracks.edit_recording_relationships('original', 'split',
                relationship=relationship['id'], now=101)
        expected_relationships[:] = [tuple(row) for row in store.conn.execute(
            'SELECT * FROM recording_relationships ORDER BY id')]
        return groups

    monkeypatch.setattr(catalog_grooming, '_official_album_track_groups', prepare)
    if update == 'split':
        assert not store.tracks.groom_catalog_batch(100)
        assert catalog_grooming._state(store.conn) == initial
        assert [tuple(row) for row in store.conn.execute(
            'SELECT * FROM recording_relationships ORDER BY id')] == expected_relationships
    else:
        assert store.tracks.groom_catalog_batch(100)
        assert catalog_grooming._state(store.conn)['version_cursor'] == first['recording_id']
        assert store.conn.execute("SELECT 1 FROM recording_relationships WHERE recording_id=? "
            "AND kind='version_group' AND source='youtube_album_track' AND status='accepted'",
            (first['recording_id'],)).fetchone()


def test_completed_catalog_work_cannot_write_a_merged_recording(store, monkeypatch):
    first = official(store, 'version', 'Song (Mixed)')
    official(store, 'original', 'Song')
    replacement = official(store, 'replacement', 'Other song')
    lookup = catalog_grooming._official_album_track_groups

    def prepare(conn, recordings):
        groups = lookup(conn, recordings)
        with store.conn.atomic():
            catalog_keys.redirect(store.conn, first['recording_id'], replacement['recording_id'], 'test', '{}')
        return groups

    monkeypatch.setattr(catalog_grooming, '_official_album_track_groups', prepare)
    assert not store.tracks.groom_catalog_batch(100)
    assert catalog_grooming._state(store.conn) == {}
    assert not store.conn.execute('SELECT 1 FROM recording_relationships').fetchone()
    monkeypatch.setattr(catalog_grooming, '_official_album_track_groups', lookup)
    sweep(store)
    assert catalog_grooming._state(store.conn)['song_versions_done']


def test_checkpoint_invalidation_cannot_be_overwritten_by_a_prepared_batch(store, monkeypatch):
    official(store, 'version', 'Song (Mixed)')
    official(store, 'original', 'Song')
    lookup = catalog_grooming._official_album_track_groups

    def prepare(conn, recordings, **kwargs):
        groups = lookup(conn, recordings, **kwargs)
        with store.conn.atomic():
            worker_settings.save(store.conn, catalog_grooming.STATE, '{"source_cursor":7}')
        return groups

    monkeypatch.setattr(catalog_grooming, '_official_album_track_groups', prepare)
    assert not store.tracks.groom_catalog_batch(100)
    assert catalog_grooming._state(store.conn) == {'source_cursor': 7}
    assert not store.conn.execute('SELECT 1 FROM recording_relationships').fetchone()


def test_failed_checkpoint_commit_rolls_back_the_relationships(store, monkeypatch):
    official(store, 'version', 'Song (Mixed)')
    official(store, 'original', 'Song')
    orig = catalog_grooming.WORKERS

    class FailWorkers:
        def write(self, conn, key, value, *args, **kwargs):
            if key == catalog_grooming.STATE:
                raise RuntimeError('Interrupted cursor write')
            return orig.write(conn, key, value, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(orig, name)

    monkeypatch.setattr(catalog_grooming, 'WORKERS', FailWorkers())
    with pytest.raises(RuntimeError, match='Interrupted cursor write'):
        store.tracks.groom_catalog_batch(100)
    assert catalog_grooming._state(store.conn) == {}
    assert not store.conn.execute('SELECT 1 FROM recording_relationships').fetchone()
