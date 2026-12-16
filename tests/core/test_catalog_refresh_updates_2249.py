"""Repository catalog writes refresh consumers without row triggers."""
import pytest

from yt_playlist.repos import discovery_candidates, recording_library, track_sources
from yt_playlist.repos import recommendation_invalidation


def test_source_metadata_noop_changed_and_failed_notification(store, monkeypatch):
    entry = store.tracks.upsert_track('catalog-refresh', 'Catalog refresh', 'Catalog artist')
    rid = store.tracks.recording_for_source('catalog-refresh')
    def revisions():
        return (store.conn.execute('SELECT refresh_revision FROM rec_vibe_pending WHERE position=0').fetchone()[0],
                store.conn.execute('SELECT revision FROM content_refreshes JOIN recordings USING(identity_key) '
                                   'WHERE id=?', (rid,)).fetchone()[0])
    before = revisions()
    with store.conn.atomic():
        track_sources.write_field(store.conn, entry, 'title', 'Catalog refresh')
    assert revisions() == before
    with store.conn.atomic():
        track_sources.write_field(store.conn, entry, 'title', 'Changed catalog title')
    assert revisions() == tuple(value+1 for value in before)
    def abort(_conn):
        raise RuntimeError('catalog notification failed')
    with monkeypatch.context() as failure:
        failure.setattr(recommendation_invalidation, 'queue_refresh', abort)
        with pytest.raises(RuntimeError, match='catalog notification'):
            with store.conn.atomic():
                track_sources.write_field(store.conn, entry, 'title', 'Rollback title')
    assert store.conn.execute('SELECT title FROM track_sources WHERE id=?', (entry,)).fetchone()[0] == 'Changed catalog title'
    assert revisions() == tuple(value+1 for value in before)


def test_discovery_projection_follows_candidate_saved_and_collection_membership(store):
    entry = store.tracks.upsert_track('catalog-discovery', 'Discovery refresh', 'Catalog artist', library=False)
    rid = store.tracks.recording_for_source('catalog-discovery')
    def flags():
        return tuple(store.conn.execute('SELECT is_discovery,has_saved_source,in_collection_album '
                                        'FROM recordings WHERE id=?', (rid,)).fetchone())
    with store.conn.atomic():
        discovery_candidates.admit_track(store.conn, rid, entry, 10.)
    assert flags() == (1, 0, 0)
    with store.conn.atomic():
        track_sources.save_to_library(store.conn, (entry,), 11.)
    assert flags() == (0, 1, 0)
    with store.conn.atomic():
        track_sources.remove_from_library(store.conn, 'catalog-discovery')
    assert flags() == (1, 0, 0)
    before = store.conn.execute('SELECT refresh_revision FROM rec_vibe_pending WHERE position=0').fetchone()[0]
    with store.conn.atomic():
        discovery_candidates.admit_track(store.conn, rid, entry, 12., merge=True)
    assert store.conn.execute('SELECT refresh_revision FROM rec_vibe_pending WHERE position=0').fetchone()[0] == before
    with store.conn.atomic():
        discovery_candidates.clear_track(store.conn, rid)
        recording_library.refresh(store.conn, (rid,))
    assert flags() == (0, 0, 0)
