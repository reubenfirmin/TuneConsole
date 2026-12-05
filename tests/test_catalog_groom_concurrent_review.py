"""Independent review: unrelated metadata must not strand a catalog batch."""

import pytest

from tests.store_fixture_support import file_consumer_store
from tests.test_catalog_song_versions import grouped, official
from yt_playlist.repos import catalog_grooming


@pytest.mark.parametrize("concurrent_update", (False, True))
def test_unrelated_source_update_does_not_discard_confirmed_song_batch(
        file_consumer_store, monkeypatch, concurrent_update):
    store = file_consumer_store
    first = official(store, "review-version", "First song (Mixed)")
    second = official(store, "review-original", "First song")
    unrelated = official(store, "review-other", "Different song", album="Old release")
    monkeypatch.setattr(catalog_grooming, "BATCH_SIZE", 2)
    lookup = catalog_grooming._official_album_track_groups
    observed = []

    def while_preparing(conn, recordings, **kwargs):
        assert recordings == [first["recording_id"], second["recording_id"]]
        groups = lookup(conn, recordings, **kwargs)
        assert groups
        if concurrent_update:
            with store._lock, store.conn.atomic():
                store.conn.execute("UPDATE track_sources SET album=? WHERE id=?",
                                   ("Corrected release", unrelated["id"]))
                # Re-read the actual batch on current state: the correction is
                # outside both requested song families and changes no proof.
                current_groups = lookup(store.conn, recordings)
            assert current_groups == groups
        observed.append(groups)
        return groups

    monkeypatch.setattr(catalog_grooming, "_official_album_track_groups", while_preparing)
    store.tracks.groom_catalog_batch(100)
    assert observed
    state = catalog_grooming._state(store.conn)
    assert state.get("version_cursor") == second["recording_id"], (
        "An unrelated metadata correction discarded the completed batch and its checkpoint",
        state,
    )
    assert grouped(store, first, second)
    assert not grouped(store, first, unrelated)
    if concurrent_update:
        assert store.conn.execute("SELECT album FROM track_sources WHERE id=?",
                                  (unrelated["id"],)).fetchone()[0] == "Corrected release"


def test_completed_catalog_batch_is_published_before_new_source_evidence(
        file_consumer_store, monkeypatch):
    """The owner's iterative rule applies to newly arriving title evidence too."""
    store = file_consumer_store
    first = official(store, "review-captured-version", "Captured song (Mixed)")
    second = official(store, "review-captured-original", "Captured song")
    monkeypatch.setattr(catalog_grooming, "BATCH_SIZE", 2)
    lookup = catalog_grooming._official_album_track_groups
    observed = []

    def after_calculation(conn, recordings, **kwargs):
        groups = lookup(conn, recordings, **kwargs)
        assert groups, "The actual matcher must have completed useful work"
        before = [tuple(row) for row in store.conn.execute(
            "SELECT id,recording_id FROM track_sources ORDER BY id")]
        with store._lock, store.conn.atomic():
            store.conn.execute("UPDATE track_sources SET orig_title=? WHERE id=?",
                               ("Later title evidence", second["id"]))
        assert [tuple(row) for row in store.conn.execute(
            "SELECT id,recording_id FROM track_sources ORDER BY id")] == before
        observed.append(groups)
        return groups

    monkeypatch.setattr(catalog_grooming, "_official_album_track_groups", after_calculation)
    store.tracks.groom_catalog_batch(100)
    assert observed
    state = catalog_grooming._state(store.conn)
    assert state.get("version_cursor") == second["recording_id"], (
        "Completed matching was discarded solely because later metadata arrived; "
        "the owner requires applying captured work and incorporating it next pass",
        state,
    )
    assert grouped(store, first, second)
