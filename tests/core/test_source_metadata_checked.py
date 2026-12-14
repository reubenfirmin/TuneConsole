"""Normal upgrades add the source check time without marking existing sources."""
from dataclasses import replace
import json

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
        assert store.conn.execute('SELECT revision FROM rec_musical_sources WHERE source_key=?',
                                  (source_key,)).fetchone()[0] == 1
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()
        store.init_schema()
        assert supplied_year(store, entry) == '2001'
    finally:
        store.conn.close()
