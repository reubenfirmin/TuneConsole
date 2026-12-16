"""Pending note claims track metadata and release changes through repositories."""
import pytest

from yt_playlist.repos import album_catalog, album_note_requests


def test_note_claim_changes_only_with_metadata_or_release_and_rolls_back(store):
    with store.conn.atomic():
        album = album_catalog.observe(store.conn, 'album-work', title='Album work', artist='Album artist')
        target = album_catalog.observe(store.conn, 'album-work-target', title='Target album', artist='Target artist')
        store.conn.execute("UPDATE album_provider_ids SET is_primary=0,equivalence_digest=?,verified_at=10 "
                           "WHERE provider='youtube' AND provider_id='album-work'", ('a'*64,))
        album_note_requests.store(store.conn, ('album-work', 'Album artist', 'Album work', None, 2000, None, None))
    claim = tuple(store.conn.execute("SELECT note_request_order,note_work_revision FROM album_provider_ids "
                                      "WHERE provider='youtube' AND provider_id='album-work'").fetchone())
    with store.conn.atomic():
        album_catalog.observe(store.conn, 'album-work', title='Album work', artist='Album artist')
    assert album_note_requests.matches(store.conn, 'album-work', claim)
    with store.conn.atomic():
        album_catalog.observe(store.conn, 'album-work', title='Changed album work', year=2001)
    assert not album_note_requests.matches(store.conn, 'album-work', claim)
    changed = tuple(store.conn.execute("SELECT note_request_order,note_work_revision FROM album_provider_ids "
                                        "WHERE provider='youtube' AND provider_id='album-work'").fetchone())
    with pytest.raises(RuntimeError):
        with store.conn.atomic():
            album_note_requests.reassociate(store.conn, album, target)
            raise RuntimeError('rollback reassociation')
    assert album_note_requests.matches(store.conn, 'album-work', changed)
    with store.conn.atomic():
        album_note_requests.reassociate(store.conn, album, target)
    assert not album_note_requests.matches(store.conn, 'album-work', changed)
    assert album_note_requests.read(store.conn)['album-work']['title'] == 'Target album'


def test_discovery_dismissal_updates_album_owner(store):
    with store.conn.atomic():
        album = album_catalog.observe(store.conn, 'album-dismiss', title='Dismiss me')
        store.conn.execute('UPDATE albums SET discovery_found_at=10 WHERE id=?', (album,))
    assert store.discovery.delete_discovered_albums(['album-dismiss']) == 1
    assert store.conn.execute('SELECT discovery_found_at FROM albums WHERE id=?', (album,)).fetchone()[0] is None
    assert store.conn.execute('SELECT title FROM albums WHERE id=?', (album,)).fetchone()[0] == 'Dismiss me'
