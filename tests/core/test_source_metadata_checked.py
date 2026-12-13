"""Normal upgrades add the source check time without marking existing sources."""
from dataclasses import replace

import pytest

from tests.test_youtube_release_year import supplied_year, RELEASE, VIDEO, ARTIST
from tests.core.predecessor_catalog import seed_entry
from yt_playlist.core.migrations import migrate, regular, schema_bootstrap
from yt_playlist.composition.store import Store


@pytest.mark.parametrize('interrupted', [False, True])
def test_upgrade_adds_an_empty_check_time(tmp_path, monkeypatch, interrupted):
    store = Store(tmp_path / 'installed.db')
    try:
        with store.conn.atomic():
            schema_bootstrap.install_release(store.conn, 1.)
        with monkeypatch.context() as predecessor:
            predecessor.setattr(regular, 'CHANGES', regular.CHANGES[:287])
            migrate(store.conn)
        store._bind_repositories()
        entry = seed_entry(store.conn, VIDEO, 'Game Over (Extended Mix)', 'Club Caviar', duration_s=421)
        with store.conn.atomic():
            store.conn.execute('UPDATE track_sources SET album=?,artist_browse_id=?,album_browse_id=?,video_type=? '
                               'WHERE id=?', ('Game Over', ARTIST, RELEASE, 'MUSIC_VIDEO_TYPE_ATV', entry))
        store.metadata_choices.select(entry, 'mb_year', '2000', 'musicbrainz', now=11)
        store.tracks.retain_youtube_year(entry, VIDEO, '2001', album_browse_id=RELEASE, now=100)

        def columns():
            return [row[1] for row in store.conn.execute('PRAGMA table_info(track_sources)')]

        before = columns()
        if interrupted:
            change = regular.CHANGES[287]

            def fail_after_add(conn, context):
                change.apply(conn, context)
                raise OSError('interrupted check-time upgrade')

            with monkeypatch.context() as failed:
                failed.setattr(regular, 'CHANGES', (*regular.CHANGES[:287], replace(change, apply=fail_after_add)))
                with pytest.raises(OSError, match='interrupted check-time'):
                    migrate(store.conn)
            assert columns() == before

        with monkeypatch.context() as target:
            target.setattr(regular, 'CHANGES', regular.CHANGES[:288])
            migrate(store.conn)
        assert columns() == [*before, 'metadata_checked_at']
        assert not store.conn.execute('SELECT 1 FROM track_sources WHERE metadata_checked_at IS NOT NULL').fetchone()
        assert supplied_year(store, entry) == '2001'
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()
        store.init_schema()
        assert supplied_year(store, entry) == '2001'
    finally:
        store.conn.close()
