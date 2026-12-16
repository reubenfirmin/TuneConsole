"""Ordinary startup queues the estimate update once and preserves worker progress."""
from contextlib import closing

import pytest

from tests.vibe_upgrade_support import save_old_measured_vibe
from tests.genre_catalog_support import bound_catalog
from yt_playlist.core.migrations import migrate, regular, schema_bootstrap, vibe_estimate_refresh
from yt_playlist.composition.store import Store


@pytest.mark.parametrize('cursor', [None, '', 'already-visited-recording'])
def test_normal_upgrade_queues_refresh_once_without_rewinding_work(tmp_path, monkeypatch, cursor):
    bound_catalog(monkeypatch)
    path = tmp_path / 'installed.db'
    store = Store(path)
    with closing(store.conn) as conn:
        # Replay the published baseline to the actual C277 predecessor, with
        # its own DDL and seeds. Later changes must not alter this fixture.
        with conn.atomic():
            schema_bootstrap.install_release(conn, 1.)
        with monkeypatch.context() as predecessor:
            predecessor.setattr(regular, 'CHANGES', regular.CHANGES[:277])
            migrate(conn, clock=lambda: 1.)
        assert conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == 277
        with conn.atomic():
            recording = conn.execute("INSERT INTO recordings(identity_key,title,artist) "
                                     "VALUES ('saved-score','Saved song','Artist')").lastrowid
            save_old_measured_vibe(conn, recording, 'relax', .8)
            conn.execute('DELETE FROM rec_vibe_pending WHERE position>0')
            if cursor is not None:
                conn.execute("INSERT INTO rec_vibe_pending(group_key,cursor) VALUES ('*',?)", (cursor,))
        measurement_fields = 'id,recording_id,vibe,score,support,source,input_digest,measured_at,used_by_model'
        fit_fields = 'recording_id,vibe,score,support,source,measurement_id,prediction_id,subgenre_key,recordings,variance'
        before_measurements = list(map(tuple, conn.execute(f'SELECT {measurement_fields} FROM measurements')))
        before_fits = list(map(tuple, conn.execute(f'SELECT {fit_fields} FROM recording_vibes')))
        before_history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        before_tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}

        # This is the same schema initialization used by an ordinary app launch.
        store.init_schema()
        pending = dict(conn.execute('SELECT group_key,cursor FROM rec_vibe_pending WHERE position>0'))
        assert pending == ({'*': cursor, '*next': ''} if cursor else {'*': ''})
        assert list(map(tuple, conn.execute(f'SELECT {measurement_fields} FROM measurements'))) == before_measurements
        assert list(map(tuple, conn.execute(f'SELECT {fit_fields} FROM recording_vibes'))) == before_fits
        upgraded_history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        assert upgraded_history[:len(before_history)] == before_history
        added = upgraded_history[len(before_history):]
        assert added[0][:2] == (278, vibe_estimate_refresh.NAME)
        assert [(version, name) for version, name, _at in added] == [
            (change.version, change.name) for change in regular.CHANGES[277:]]
        assert {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")} == (
            before_tables - {'mood_events', 'vibe_versions', 'recommendation_generations',
                             'recommendation_surface_pools', 'recommendation_generation_surfaces'} | {
                'content_refresh_queue', 'recommendation_exposure_counts',
                'genre_catalog_state', 'genre_default_baseline',
                'playlist_merge_dismissals', 'playlist_merge_dismissal_members',
                'player_event_seeds', 'play_event_sources',
                'mix_choice_options', 'mix_choice_descriptor_genres',
                'artist_credit_members', 'source_association_events',
                'field_metadata_selections', 'recording_enrichment_runs',
                'recording_metadata_events', 'source_metadata_choices',
                'discovery_impressions', 'discovery_origin_fetches',
                'enrichment_provider_outcomes', 'paid_description_access',
                'track_source_artwork_releases', 'taste_axis_graduations'})

        # Simulate worker progress before shutting down. Reopen must retain it.
        with conn.atomic():
            conn.execute("UPDATE rec_vibe_pending SET cursor='continued' WHERE group_key='*'")
        interrupted = list(map(tuple, conn.execute('SELECT * FROM rec_vibe_pending ORDER BY position')))

    reopened = Store(path)
    with closing(reopened.conn) as conn:
        reopened.init_schema()
        assert list(map(tuple, conn.execute('SELECT * FROM rec_vibe_pending ORDER BY position'))) == interrupted
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version'))) == upgraded_history
        # After consumption, another launch must not queue the same update again.
        with conn.atomic():
            conn.execute('DELETE FROM rec_vibe_pending WHERE position>0')
    completed = Store(path)
    with closing(completed.conn) as conn:
        completed.init_schema()
        assert conn.execute('SELECT 1 FROM rec_vibe_pending WHERE position>0').fetchone() is None
        assert not conn.execute('PRAGMA foreign_key_check').fetchone()
