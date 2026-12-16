"""Normal upgrades retire source cursors without losing supplied or selected years."""
from dataclasses import replace
import json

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
        from yt_playlist.core import metadata_file_contract
        from yt_playlist.core.migrations import metadata_file_layout
        from yt_playlist.core.native_metadata_policy import source_key as native_source_key
        from yt_playlist.repos import metadata_runtime

        source_key = native_source_key('youtube', 'release', RELEASE)
        native_file = metadata_file_layout.metadata_path(
            store._db_path.with_name(store._db_path.name + '.metadata-runtime'), 'native', (source_key,), 1
        )
        native_file.parent.mkdir(parents=True, exist_ok=True)
        native_file.write_bytes(metadata_file_contract.encode(
            'native', (source_key,), 1,
            {'observations': {'year': {'value': '2001', 'kind': 'fact'}},
             'field_sources': {'year': ['run-yt', 100.0]}, 'at': 100.0, 'history': []},
        ))
        with store.conn.atomic():
            provider = metadata_runtime.provider_id(store.conn, 'musicbrainz')
            store.conn.execute(
                'UPDATE track_sources SET mb_year=?,effective_mb_year=?,metadata_selections=? WHERE id=?',
                ('2000', '2000', json.dumps({'mb_year': [None, None, None, None, provider]}), entry),
            )
            store.conn.execute(
                "INSERT INTO rec_musical_sources(source_key,provider,scope,entity_id,revision,accepted_run,accepted_at) "
                "VALUES (?,'youtube','release',?,1,'run-yt',100.0)",
                (source_key, RELEASE),
            )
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
