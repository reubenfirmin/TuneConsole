"""Captured-result publication is the normal iterative worker path (#1988)."""
from contextlib import closing
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.controllers import analytics_preparation
from yt_playlist.core.db_revisions import Revisions
from yt_playlist.composition.store import Store
from yt_playlist.rec import home_prepared, listening_analytics as analytics, progressive
from yt_playlist.repos import catalog_grooming, worker_settings
from yt_playlist.repos.model_state import RecordingModelUpdate


@pytest.mark.parametrize('method', ['publish', 'publish_ordered'])
@pytest.mark.parametrize('change', ['same_connection', 'external_commit'])
def test_default_snapshot_publication_permits_ordinary_changes_and_external_commits(
        file_backed_store, method, change):
    store = file_backed_store
    store.settings.set_setting('input', 'before')
    store.settings.set_setting('output', 'old')

    with store.read_snapshot() as snapshot:
        assert snapshot.store.settings.get_setting('input') == 'before'
        if change == 'same_connection':
            store.settings.set_setting('input', 'after')
        else:
            with closing(sqlite3.connect(store._db_path)) as other, other:
                other.execute("UPDATE settings SET value='external' WHERE key='input'")
        # Strict opt-in still rejects changed tracked inputs and external writers.
        assert not getattr(snapshot, method)(
            lambda: pytest.fail('Strict validation published stale input'), validate_inputs=True)
        # Default captured-result publication applies completed work while newer input remains.
        assert getattr(snapshot, method)(lambda: store.settings.set_setting('output', 'captured'))

    assert store.settings.get_setting('output') == 'captured'
    assert store.settings.get_setting('input') == ('after' if change == 'same_connection' else 'external')


@pytest.mark.parametrize('method', ['publish', 'publish_ordered'])
@pytest.mark.parametrize('boundary', ['schema_ddl', 'database_readmission'])
def test_default_snapshot_publication_still_rejects_schema_and_admission_changes(
        file_backed_store, method, boundary):
    store = file_backed_store
    store.settings.set_setting('output', 'old')

    with store.read_snapshot() as snapshot:
        snapshot.store.settings.get_setting('output')
        if boundary == 'schema_ddl':
            with store.conn:
                store.conn.execute('CREATE TABLE snapshot_boundary_probe (value TEXT)')
        else:
            Revisions.unbind(store.conn)
            store._snapshot_revisions = Revisions(store.conn)
            store._database_generation = getattr(store, '_database_generation', 0) + 1
        assert not getattr(snapshot, method)(lambda: pytest.fail('Published across schema/admission boundary'))

    assert store.settings.get_setting('output') == 'old'
    if boundary == 'schema_ddl':
        assert store.maintenance_diagnostics.reasons[('unscoped', 'schema')] >= 1


def test_catalog_work_sweep_publishes_checkpoint_despite_unrelated_metadata_edit_and_guards_state(
        file_backed_store, monkeypatch):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    early = store.tracks.upsert_track('vid-early', 'Early Song', 'Early Artist', 'Early Album', 200)
    later = store.tracks.upsert_track('vid-later', 'Early Song (Live)', 'Later Artist', 'Later Album', 210)
    early_rid = store.tracks.catalog_subject(early)['recording_id']
    later_rid = store.tracks.catalog_subject(later)['recording_id']
    playlist = store.playlists.upsert_playlist(account, 'PL1', 'Saved', 2, '', 1)
    store.playlists.set_playlist_tracks(playlist, [early, later])

    initial = {'metadata_search': True, 'cursor': later_rid, 'retries': {str(early_rid): 200}}
    with store.conn.atomic():
        worker_settings.save(store.conn, catalog_grooming.WORK_STATE, json.dumps(initial))

    original = catalog_grooming.prepare_work_subject

    def edit_unrelated_mid_sweep(conn, now):
        result = original(conn, now)
        store.tracks.set_track_genre(later, 'Techno')
        return result

    monkeypatch.setattr(catalog_grooming, 'prepare_work_subject', edit_unrelated_mid_sweep)
    subject = store.tracks.next_catalog_work_subject(100)
    assert subject is None
    saved_state = json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE, '{}'))
    assert saved_state['next_at'] == 100 + catalog_grooming.WORK_REVISIT_SECONDS
    assert str(early_rid) in saved_state['retries']

    # A concurrent change to the concrete WORK_STATE destination itself is still rejected.
    with store.conn.atomic():
        worker_settings.save(store.conn, catalog_grooming.WORK_STATE, json.dumps(initial))

    def edit_checkpoint_mid_sweep(conn, now):
        result = original(conn, now)
        with store.conn.atomic():
            worker_settings.save(store.conn, catalog_grooming.WORK_STATE,
                                 json.dumps({**initial, 'cursor': later_rid + 1}))
        return result

    monkeypatch.setattr(catalog_grooming, 'prepare_work_subject', edit_checkpoint_mid_sweep)
    assert store.tracks.next_catalog_work_subject(100) is None
    after = json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE, '{}'))
    assert after['cursor'] == later_rid + 1


def test_listening_analytics_publishes_despite_intervening_play_and_metadata_update(
        file_backed_store, monkeypatch):
    store = file_backed_store
    now = 1_750_000_000
    account = store.accounts.upsert_account('Main', None, True)
    tid = store.tracks.upsert_track('v1', 'Track One', 'Artist One', 'Album One', 200)
    key = store.tracks.identity_key_for_video('v1')
    store.history.import_play_events(account, [(key, 'v1', now - 3600)])

    original = analytics_preparation.calculate

    def intervening_activity(analytics_port, playlists, settings, player_events, at, **kwargs):
        result = original(analytics_port, playlists, settings, player_events, at, **kwargs)
        store.history.import_play_events(account, [(key, 'v1', at - 60)])
        store.tracks.set_track_genre(tid, 'House')
        return result

    monkeypatch.setattr(analytics_preparation, 'calculate', intervening_activity)
    published = analytics.build(store, now)
    assert published is not None
    assert store.listening_analytics.encoded() is not None


def test_progressive_fit_publishes_across_intervening_evidence_but_rejects_competing_basis(
        file_backed_store, monkeypatch):
    from yt_playlist.rec import content_model

    store = file_backed_store
    ids = []
    for i in range(12):
        tid = store.tracks.upsert_track(f'v{i}', f'Song {i}', f'Artist {i % 3}', f'Album {i % 3}', 200)
        store.tracks.set_track_genre(tid, ('Techno', 'Jazz', 'Rock')[i % 3])
        store.tracks.set_track_year(tid, str(1990 + i))
        ids.append(tid)
    p = progressive.Preparation(store)
    while p.capture(1000):
        pass

    build = content_model.build_library_content
    intervened = []

    def add_evidence_mid_fit(inputs, *, genre_axes=None):
        result = build(inputs, genre_axes=genre_axes)
        if not intervened:
            store.tracks.set_track_genre(ids[0], 'Ambient')
            intervened.append(True)
        return result

    monkeypatch.setattr(content_model, 'build_library_content', add_evidence_mid_fit)
    assert p.fit(1000)
    assert intervened == [True]
    assert store.prepared_content.has_pending()
    before = store.rec_model.content_generation()
    assert before['generation']

    # Drain the newly queued evidence and verify a competing basis publisher is still rejected.
    while p.capture(1060):
        pass
    for tid in ids[1:5]:
        store.tracks.set_track_genre(tid, 'Classical')
    while p.capture(1061):
        pass

    def competing_publisher(inputs, *, genre_axes=None):
        store.rec_model.publish_model_state(recording=RecordingModelUpdate(generation='competing-basis'))
        return build(inputs, genre_axes=genre_axes)

    monkeypatch.setattr(content_model, 'build_library_content', competing_publisher)
    assert not p.fit(2000)
    assert store.rec_model.recording_state().generation == 'competing-basis'


def test_superseded_churn_table_lists_are_removed():
    from yt_playlist.rec import recording_ranking, mode_rules as mode_surfaces

    assert not hasattr(home_prepared, '_PREPARATION_CHURN_TABLES')
    assert not hasattr(recording_ranking, 'RANKING_CHURN_TABLES')
    assert not hasattr(mode_surfaces, 'RANKING_CHURN_TABLES')
