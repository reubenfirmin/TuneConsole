"""Preserve populated documents through the normal installed-library upgrade."""
from contextlib import closing
from base64 import b64encode
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular
from yt_playlist.repos import catalog_grooming, worker_settings
from yt_playlist.repos.sync_state import head as sync_head
from yt_playlist.core.migrations import (choice_learning_files, tv_state_files, audio_annotation_files,
    spotify_record_files, worker_document_files, model_state_files, taste_control_files,
    action_inventory_files, playlist_undo_files, model_run_files, recipe_selection_files,
    local_state_files, provider_document_files, playback_document_files, home_demand_files, clicked_selection_files,
    background_document_files, catalog_redirect_files)
from yt_playlist.repos.state_document_files import (CHOICES, TV, SPOTIFY, WORKERS, MODEL_STATE,
    TASTE, LOCAL, PROVIDERS, PLAYBACK, RECIPES, PLAYLIST_UNDO, ANNOTATIONS, ACTION_BACKUPS, PREPARATION, MODEL_RUNS,
    SYNC, FIT, REDIRECTS)
from yt_playlist.repos.worker_documents import DEFAULTS

UPGRADES = (choice_learning_files, tv_state_files, audio_annotation_files, spotify_record_files,
    worker_document_files, model_state_files, taste_control_files, action_inventory_files,
    playlist_undo_files, model_run_files, recipe_selection_files, local_state_files,
    provider_document_files, playback_document_files, home_demand_files, clicked_selection_files,
    background_document_files, catalog_redirect_files)


def capture(conn):
    expected = []
    settings = dict(conn.execute('SELECT key,value FROM settings'))
    for owner in (WORKERS, MODEL_STATE, TASTE, LOCAL, SYNC):
        for key in owner.names:
            if key in settings:
                value = json.loads(settings[key])
                if owner == WORKERS and value == DEFAULTS.get(key):
                    continue
                if owner == LOCAL and not value:
                    continue
                expected.append((owner, key, value))
    for key, raw in settings.items():
        if key in choice_learning_files.KEYS:
            expected.append((CHOICES, key.removeprefix('choice_learned:'), json.loads(raw)))
        elif key.startswith(('spotify_import_record:', 'spotify_transfer_record:', 'spotify_history_source:')) or key in SPOTIFY.names:
            value = json.loads(raw)
            if not (key.endswith(':next_id') and value == 1):
                expected.append((SPOTIFY, key, value))
        elif key in tv_state_files.KEYS and key != 'tv_artwork':
            expected.append((TV, tv_state_files.KEYS[key], json.loads(raw)))
        elif key in home_demand_files.KEYS:
            expected.append((PREPARATION, key, json.loads(raw)))
    columns = (
        ('artists', 'lastfm_similar_json', PROVIDERS, 'similar:'),
        ('album_provider_ids', 'note_json', PROVIDERS, 'note:'),
        ('album_provider_ids', 'share_json', PROVIDERS, 'share:'),
        ('album_description_requests', 'outcome_json', PROVIDERS, 'description:'),
        ('albums', 'playback_video_ids', PLAYBACK, 'album:'),
        ('radio_sessions', 'first_sounds', PLAYBACK, 'first-sounds:'),
        ('playlists', 'edit_undo', PLAYLIST_UNDO, 'playlist:'),
        ('playlist_scopes', 'recipe_facets', RECIPES, 'facets:'),
        ('road_trip_recipes', 'selections', RECIPES, 'road-trip:'),
        ('road_trip_recipes', 'draft_selections', RECIPES, 'draft:'),
        ('actions', 'backup_inventory', ACTION_BACKUPS, 'action:'),
        ('accounts', 'sync_progress', SYNC, 'account:'),
        ('playlist_scopes', 'sync_progress', SYNC, 'scope:'),
    )
    for table, column, owner, prefix in columns:
        if column not in {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}:
            continue
        identity = 'provider_id' if table == 'album_provider_ids' else 'id'
        for key, raw in conn.execute(f'SELECT {identity},{column} FROM {table} WHERE {column} IS NOT NULL'):
            value = json.loads(raw)
            if table == 'actions' and not value:
                continue
            expected.append((owner, prefix + str(key), value))
    if 'labels_json' in {row[1] for row in conn.execute('PRAGMA table_info(audio_annotations)')}:
        for key, labels, archive in conn.execute("SELECT id,labels_json,archive_json FROM audio_annotations WHERE kind<>'playback'"):
            expected.append((ANNOTATIONS, f'annotation:{key}', {'labels': json.loads(labels), 'archive': json.loads(archive)}))
    for key, raw in conn.execute("SELECT id,payload FROM player_events WHERE kind='taste_steering' AND payload IS NOT NULL"):
        expected.append((PLAYBACK, f'steering:{key}', json.loads(raw)))
    artwork = json.loads(settings['tv_artwork']) if 'tv_artwork' in settings else None
    artist_values = {str(key): json.loads(raw) for key, raw in conn.execute('SELECT id,tv_artwork FROM artists WHERE tv_artwork IS NOT NULL')}
    if artwork is not None or artist_values:
        expected.append((TV, 'artwork', {**(artwork or {'results': {}, 'requests': {}, 'revisions': {}}), 'artist_values': artist_values}))
    for identity, raw, forecasts, restore in conn.execute('SELECT id,result_json,forecast_series,restore_artifact FROM rec_model_selection_runs'):
        expected.append((MODEL_RUNS, f'result:{identity}', json.loads(raw)))
        if json.loads(forecasts):
            expected.append((MODEL_RUNS, f'forecast:{identity}', json.loads(forecasts)))
        vectors = model_run_files.restore_vectors(restore)
        if vectors:
            expected.append((MODEL_RUNS, f'restore:{identity}', [[key, b64encode(vector).decode('ascii')] for key, vector in vectors]))
    for lane, epoch, include, avoid in conn.execute("""
            SELECT g.clicked_lane,g.clicked_epoch,g.clicked_include_genres,g.clicked_avoid_genres
            FROM recommendation_generations g JOIN recommendation_generation_surfaces h
            ON h.generation_id=g.id AND h.surface='home_pool:' || g.clicked_lane WHERE h.selected=1"""):
        expected.append((PREPARATION, f'clicked:{lane}', {
            'lane': lane, 'epoch': epoch, 'include_genres': json.loads(include or '[]'),
            'avoid_genres': json.loads(avoid or '[]')}))
    fit = conn.execute('SELECT acousticbrainz_fit FROM rec_vibe_pending WHERE position=0').fetchone()
    if fit is not None and fit[0] is not None:
        expected.append((FIT, 'current', json.loads(fit[0])))
    for identity, source in conn.execute('SELECT id,redirect_source FROM artists WHERE redirect_source IS NOT NULL'):
        expected.append((REDIRECTS, f'artist:{identity}', {'source': source}))
    for identity, source, evidence in conn.execute('SELECT id,redirect_source,redirect_evidence FROM recordings WHERE redirect_source IS NOT NULL'):
        expected.append((REDIRECTS, f'recording:{identity}', {'source': source, 'evidence': evidence}))
    return expected


def test_file_first_upgrade_and_restart(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    # Complete earlier upgrades before capturing this batch's inputs. Those
    # upgrades can legitimately relocate referenced files or normalize records.
    predecessor = Store(path)
    try:
        boundary = next(i for i, change in enumerate(regular.CHANGES) if change.name == choice_learning_files.NAME)
        with monkeypatch.context() as prior:
            prior.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(predecessor.conn, prepare_change=lambda name, now:
                    predecessor._application.prepare_migration(predecessor, name, now))
    finally:
        predecessor.conn.close()
    with closing(sqlite3.connect(path)) as conn:
        expected = capture(conn)
        history = conn.execute('SELECT * FROM schema_changes ORDER BY version').fetchall()
        counts = {table: conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                  for table in ('recordings', 'track_sources', 'playlists', 'actions', 'audio_annotations')}
    for restart in range(2):
        store = Store(path)
        try:
            store.init_schema()
            for upgrade in UPGRADES:
                upgrade.validate(store.conn)
            for owner, name, value in expected:
                assert owner.read(store.conn, name) == value, (owner.domain, name)
            assert [tuple(row) for row in store.conn.execute('SELECT * FROM schema_changes ORDER BY version')][:len(history)] == history
            assert {table: store.conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for table in counts} == counts
            assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
            # Exercise ordinary writes and file ownership through application APIs.
            if restart == 0:
                store.settings.set_setting('local_music_scan_checkpoint', json.dumps({'after': 'migration-check'}))
                expected = [(owner, name, value) for owner, name, value in expected
                            if (owner, name) != (LOCAL, 'local_music_scan_checkpoint')]
                expected.append((LOCAL, 'local_music_scan_checkpoint', {'after': 'migration-check'}))
                recording = store.conn.execute('SELECT id FROM recordings ORDER BY id LIMIT 1').fetchone()[0]
                with store.conn.atomic():
                    catalog_grooming._defer_sweep_subject(store.conn, catalog_grooming.WORK_STATE, recording, 100)
                checkpoint = json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE))
                assert checkpoint['retries'][str(recording)] == 100 + catalog_grooming.REVISIT_SECONDS
                expected = [(owner, name, value) for owner, name, value in expected
                            if (owner, name) != (WORKERS, catalog_grooming.WORK_STATE)]
                expected.append((WORKERS, catalog_grooming.WORK_STATE, checkpoint))
                run = store.model_selection.start_selection(100, {'kind': 'daily', 'status': 'running'})
                store.model_selection.repository.save_previous(run, [(recording, b'\x00' * 192)])
                store.model_selection.save_model_forecast(run, 101, {'predicted': [recording]})
                assert store.model_selection.repository.restore_facts(run)['vectors'] == [(recording, b'\x00' * 192)]
                expected.extend([
                    (MODEL_RUNS, f'result:{run}', {'kind': 'daily', 'status': 'running'}),
                    (MODEL_RUNS, f'forecast:{run}', [[101, json.dumps({'predicted': [recording]})]]),
                    (MODEL_RUNS, f'restore:{run}', [[recording, b64encode(b'\x00' * 192).decode('ascii')]]),
                ])
                draw_number = store.tv_preparation.draw()[0]
                videos = [row[0] for row in store.conn.execute(
                    'SELECT video_id FROM track_sources WHERE video_id IS NOT NULL ORDER BY id LIMIT 2')]
                store.tv_preparation.record_draw(videos)
                assert store.tv_preparation.draw()[0] == draw_number + 1
                revision = store.sync.begin_attempt(200)
                checkpoint = store.sync.checkpoint(201,
                    {'status': 'partial', 'accounts': {}, 'resources': {
                        'album_tracks': {'status': 'partial', 'cursor': 'actual-library-check'}}},
                    expected_revision=revision, previous={})
                assert store.sync.state()['resources']['album_tracks']['cursor'] == 'actual-library-check'
                store.settings.set_setting('spotify_import_report', json.dumps({'imported': 7, 'skipped': 2}))
                changed = [(TV, 'draw'), (SPOTIFY, 'spotify_import_report')]
                expected = [(owner, name, value) for owner, name, value in expected
                            if owner != SYNC and (owner, name) not in changed]
                expected.extend((owner, name, owner.read(store.conn, name)) for owner, name in changed)
                expected.extend((SYNC, name, value) for name, value in SYNC.entries(store.conn, ''))
            else:
                assert json.loads(store.settings.get_setting('local_music_scan_checkpoint')) == {'after': 'migration-check'}
                assert store.model_selection.model_forecasts(run) == [{'made_at': 101, 'predicted': [recording]}]
                assert store.tv_preparation.draw()[0] == draw_number + 1
                assert store.tv_preparation.draw()[2] == videos
                assert json.loads(store.settings.get_setting('spotify_import_report')) == {'imported': 7, 'skipped': 2}
                assert store.sync.state()['resources']['album_tracks']['cursor'] == 'actual-library-check'
                assert sync_head(store.conn)['phase'] == 'running'
                store.sync.finish_attempt(202, {'status': 'complete', 'accounts': {}, 'resources': {
                    'album_tracks': {'status': 'complete'}}}, expected_revision=revision, previous=checkpoint)
                assert store.sync.state()['status'] == 'complete'
                with store.conn.atomic():
                    catalog_grooming._finish_sweep_state(store.conn, catalog_grooming.WORK_STATE, recording)
                assert str(recording) not in json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE)).get('retries', {})
            report['target_schema'] = store.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0]
        finally:
            store.conn.close()
    report.update(preserved_documents=len(expected), preserved_counts=counts, upgrade='passed', restart='passed')
    report_file('/tmp/file-first-json-actual.json').write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
