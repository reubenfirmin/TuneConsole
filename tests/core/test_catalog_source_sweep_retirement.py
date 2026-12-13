"""Normal upgrades retire source cursors without losing supplied or selected years."""
from dataclasses import replace

import pytest

from tests.test_youtube_release_year import supplied_year, RELEASE, VIDEO, ARTIST
from tests.core.predecessor_catalog import seed_entry
from yt_playlist.core.migrations import migrate, regular, schema_bootstrap
from yt_playlist.composition.store import Store


@pytest.mark.parametrize('interrupted', [False, True])
def test_upgrade_preserves_years_and_retires_only_source_sweep(tmp_path, monkeypatch, interrupted):
    store = Store(tmp_path / 'installed.db')
    try:
        with store.conn.atomic():
            schema_bootstrap.install_release(store.conn, 1.)
        with monkeypatch.context() as predecessor:
            predecessor.setattr(regular, 'CHANGES', regular.CHANGES[:286])
            migrate(store.conn)
        store._bind_repositories()
        entry = seed_entry(store.conn, VIDEO, 'Game Over (Extended Mix)', 'Club Caviar', duration_s=421)
        with store.conn.atomic():
            store.conn.execute('UPDATE track_sources SET album=?,artist_browse_id=?,album_browse_id=?,video_type=? '
                               'WHERE id=?', ('Game Over', ARTIST, RELEASE, 'MUSIC_VIDEO_TYPE_ATV', entry))
        store.metadata_choices.select(entry, 'mb_year', '2000', 'musicbrainz', now=11)
        store.tracks.retain_youtube_year(entry, VIDEO, '2001', album_browse_id=RELEASE, now=100)
        with store.conn.atomic():
            store.conn.execute('INSERT INTO settings(key,value) VALUES (?,?)',
                ('catalog_source_metadata_sweep', '{"year_cursor":292,"year_next_at":3700}'))
        history = [tuple(row) for row in store.conn.execute('SELECT * FROM schema_changes ORDER BY version')]
        settings = dict(store.conn.execute('SELECT key,value FROM settings'))
        if interrupted:
            change = regular.CHANGES[286]

            def fail_after_delete(conn, context):
                change.apply(conn, context)
                raise OSError('interrupted source-sweep retirement')

            with monkeypatch.context() as failed:
                failed.setattr(regular, 'CHANGES', (*regular.CHANGES[:286], replace(change, apply=fail_after_delete)))
                with pytest.raises(OSError, match='interrupted source-sweep'):
                    migrate(store.conn)
            assert dict(store.conn.execute('SELECT key,value FROM settings')) == settings
            assert [tuple(row) for row in store.conn.execute('SELECT * FROM schema_changes ORDER BY version')] == history

        with monkeypatch.context() as target:
            target.setattr(regular, 'CHANGES', regular.CHANGES[:287])
            migrate(store.conn)
        expected = {key: value for key, value in settings.items() if key != 'catalog_source_metadata_sweep'}
        assert dict(store.conn.execute('SELECT key,value FROM settings')) == expected
        migrate(store.conn)
        assert supplied_year(store, entry) == '2001'
        assert store.tracks.get_track_enrichment(entry)[1] == '2000'
        assert [tuple(row) for row in store.conn.execute('SELECT * FROM schema_changes WHERE version<=286 ORDER BY version')] == history
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()
        store.init_schema()
        assert supplied_year(store, entry) == '2001'
    finally:
        store.conn.close()
