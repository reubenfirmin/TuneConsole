"""Rehearse C317–C324 and complete repository writes on the private library."""
from contextlib import closing
import hashlib
import json
import time
from uuid import uuid4

import pytest

from tests.library_image.fixtures import managed_database, report_file
from tests.core import test_recovery_operation_updates_2249 as operations
from tests.core import test_recovery_reference_updates_2249 as references
from tests.core import test_prepared_input_updates_2249 as preparation
from tests.core import test_native_queue_updates_2249 as native
from tests.core import test_sample_embedding_updates_2249 as samples
from tests.core import test_catalog_refresh_updates_2249 as catalog
from tests.core import test_source_projection_updates_2249 as projection
from tests.core import test_album_work_updates_2249 as albums
from tests.test_audio_vibes import sample
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular
from yt_playlist.core.migrations import remove_recovery_operation_triggers, remove_recovery_reference_triggers
from yt_playlist.core.migrations import remove_prepared_input_triggers, remove_native_queue_triggers, remove_sample_embedding_triggers
from yt_playlist.core.migrations import remove_catalog_refresh_triggers, remove_source_projection_triggers, remove_album_work_triggers
from yt_playlist.repos import collection_recovery_epoch, prepared_inputs, sample_identity, spotify_records
from yt_playlist.repos import content_work, worker_settings

UPGRADES = (remove_recovery_operation_triggers, remove_recovery_reference_triggers,
            remove_prepared_input_triggers, remove_native_queue_triggers, remove_sample_embedding_triggers,
            remove_catalog_refresh_triggers, remove_source_projection_triggers, remove_album_work_triggers)


def _fingerprint(conn, table):
    digest, count = hashlib.sha256(), 0
    for row in conn.execute(f'SELECT * FROM {table} ORDER BY 1,2'):
        digest.update(repr(tuple(row)).encode()+b'\n')
        count += 1
    return count, digest.hexdigest()


def test_actual_eight_cutovers_complete_writers_and_costs(monkeypatch, tmp_path):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    store = Store(path)
    try:
        with closing(store.conn) as conn:
            with monkeypatch.context() as previous:
                previous.setattr(regular, 'CHANGES', regular.CHANGES[:316])
                store.init_schema()
            tables = ('recordings', 'track_sources', 'artists', 'actions', 'action_steps', 'playlist_scopes',
                      'radio_sessions', 'road_trip_recipes', 'collection_file_writes', 'settings',
                      'prepared_recording_inputs', 'rec_musical_sources', 'rec_musical_links', 'recording_identifiers',
                      'sample_attributes', 'artist_embedding_files', 'recording_embedding_files',
                      'albums', 'album_provider_ids', 'album_track_occurrences', 'metadata_conflicts')
            before = {table: _fingerprint(conn, table) for table in tables}
            report['cutovers'] = []
            counts = (264, 249, 243, 234, 227, 221, 208, 202, 199)
            for index, upgrade in enumerate(UPGRADES):
                version = 317+index
                old = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
                history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
                with monkeypatch.context() as boundary:
                    boundary.setattr(regular, 'CHANGES', regular.CHANGES[:version])
                    migrate(conn)
                    store.init_schema()
                new = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
                assert old-new == set(upgrade.NAMES)
                assert (len(old), len(new)) == counts[index:index+2]
                assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:-1] == history
                assert {table: _fingerprint(conn, table) for table in tables} == before
                report['cutovers'].append(dict(version=version, before=len(old), after=len(new)))
            report['preserved'] = before
            store.init_schema()

            checks = (
                ('operation-recovery', lambda: operations.test_action_publication_replay_retirement_and_notification_rollback(store, monkeypatch)),
                ('playlist-recovery', lambda: operations.test_playlist_references_and_unrelated_writes(store)),
                ('reference-recovery', lambda: references.test_spotify_bulk_retirement_marks_once_and_sync_progress_without_reference_is_quiet(store)),
                ('artist-recovery', lambda: references.test_artist_reference_publication_and_retirement(store)),
                ('prepared-page', lambda: preparation.test_prepared_page_replay_retraction_and_notification_rollback(store, monkeypatch)),
                ('native-cursor', lambda: native.test_source_revision_restarts_pending_cursor_and_exact_replay_is_quiet(store)),
                ('identifiers', lambda: native.test_identifier_batch_queues_once_and_replay_is_quiet(store)),
                ('samples', lambda: samples.test_sample_reservation_completion_replay_remap_and_rollback(store, monkeypatch)),
                ('output-retirement', lambda: samples.test_redirect_retires_prepared_outputs_in_same_transaction(store)),
                ('artist-output-retirement', lambda: samples.test_artist_redirect_retires_its_embeddings_and_preserves_other_owners(store)),
                ('catalog-metadata', lambda: catalog.test_source_metadata_noop_changed_and_failed_notification(store, monkeypatch)),
                ('discovery-scope', lambda: catalog.test_discovery_projection_follows_candidate_saved_and_collection_membership(store)),
                ('source-selection', lambda: projection.test_effective_metadata_explicit_choice_and_library_preference(store)),
                ('source-reassociation', lambda: projection.test_reassociation_updates_occurrence_and_both_source_projections(store)),
                ('local-source-reassociation', lambda: projection.test_local_reassociation_publishes_selected_score_evidence_and_replay_is_quiet(store, tmp_path, monkeypatch)),
                ('runtime-retirement', lambda: projection.test_source_and_recording_retirement_remove_runtime_conflict_heads(store)),
                ('album-note-claims', lambda: albums.test_note_claim_changes_only_with_metadata_or_release_and_rolls_back(store)),
                ('album-dismissal', lambda: albums.test_discovery_dismissal_updates_album_owner(store)),
            )
            report['writer_checks'] = []
            for name, check in checks:
                check()
                report['writer_checks'].append(name)

            report['complete_writer_costs'] = _costs(store, monkeypatch)
            store.init_schema()
            assert not conn.execute('PRAGMA foreign_key_check').fetchall()
            report['restart_and_foreign_keys'] = 'passed'
    finally:
        report_file('2249-to199-actual.json').write_text(json.dumps(report, indent=2)+'\n')


def _costs(store, monkeypatch):
    conn, costs = store.conn, {}
    for kind, upgrade in (('references', remove_recovery_reference_triggers),
                          ('preparation', remove_prepared_input_triggers),
                          ('identifiers', remove_native_queue_triggers),
                          ('samples', remove_sample_embedding_triggers)):
        costs[kind] = {}
        for implicit in (True, False):
            label = 'implicit' if implicit else 'explicit'
            token = f'2249-cost-{kind}-{label}'
            entry = store.tracks.upsert_track(token, token, '2249 cost artist')
            rid = store.tracks.recording_for_source(token)
            key = conn.execute('SELECT identity_key FROM recordings WHERE id=?', (rid,)).fetchone()[0]
            if kind == 'references':
                with conn.atomic():
                    for index in range(32):
                        spotify_records.save(conn, spotify_records.IMPORT+str(index),
                            {'id': index, 'recovery_filename': token+str(index)})
                revision = lambda: collection_recovery_epoch.revision(conn)
                operation = lambda: _clear_spotify(conn)
            elif kind == 'preparation':
                # Eight independently measured owners already exercised the
                # measured-evidence path above; this page measures the group clock.
                ids = list(conn.execute('SELECT identity_key FROM recordings WHERE redirect_recording_id IS NULL '
                                        'ORDER BY id LIMIT 32'))
                fields = prepared_inputs.flatten({'library': {'genre': 'Ambient', 'year': '2000', 'audio': {}},
                                                   'discovered': None})
                rows = [(row[0], fields, hashlib.sha256((token+row[0]).encode()).hexdigest(), False) for row in ids]
                revision = lambda: int(worker_settings.read(conn, 'group_input_serial'))
                operation = lambda: store.prepared_content.repository.publish_capture(rows, 30.)
            elif kind == 'identifiers':
                revision = lambda: conn.execute('SELECT q.revision FROM content_refreshes q JOIN recordings r USING(identity_key) WHERE r.id=?', (rid,)).fetchone()[0]
                identifiers = [str(uuid4()) for _ in range(32)]
                operation = lambda: store.enrichment_state.repository.store_enrichment_log(
                    dict(entry_id=entry, recording_id=rid, video_id=token), token, 'musicbrainz', 'id', '', 30.,
                    scope='recording', scheme='musicbrainz', identifiers=identifiers)
            else:
                remaps = []
                for index in range(32):
                    data = dict(sample(), video_id=token)
                    store.audio_vibes.repository.reserve_sample(data,
                        {'filename': token+str(index), 'content_digest': 'a'*64}, 30., expected=[])
                    remaps.append((token+'-moved-'+str(index), data['id']))
                revision = lambda: conn.execute('SELECT q.revision FROM content_refreshes q JOIN recordings r USING(identity_key) WHERE r.id=?', (rid,)).fetchone()[0]
                operation = lambda: _remap(conn, remaps)
            if implicit:
                current_trigger_overrides = {
                    'collection_recovery_changed_settings_delete': (
                        "CREATE TRIGGER collection_recovery_changed_settings_delete "
                        "AFTER DELETE ON collection_file_writes "
                        "WHEN OLD.kind='spotify-records' AND OLD.owner_id GLOB 'spotify_*_record:*' "
                        "BEGIN UPDATE collection_file_writes SET ownership_revision=ownership_revision+1 WHERE id=0; END"
                    ),
                }
                with conn.atomic():
                    for sql in upgrade.predecessor(()):
                        conn.execute(current_trigger_overrides.get(sql.split()[2], sql))
            before, writes, steps = revision(), conn.total_changes, 0
            def progress():
                nonlocal steps
                steps += 100
                return 0
            conn.set_progress_handler(progress, 100)
            started = time.perf_counter()
            try:
                with monkeypatch.context() as trial:
                    if implicit:
                        if kind == 'references':
                            trial.setattr(collection_recovery_epoch, 'changed', lambda _conn: None)
                        elif kind == 'preparation':
                            trial.setattr(prepared_inputs, 'publish_changes', lambda _conn, **_kw: None)
                        elif kind == 'identifiers':
                            trial.setattr(content_work, 'for_recording', lambda *_args, **_kw: None)
                        else:
                            trial.setattr(sample_identity, 'changed', lambda *_args: None)
                    operation()
                costs[kind][label] = dict(seconds=time.perf_counter()-started, changed_rows=conn.total_changes-writes,
                    vm_steps_rounded=steps, revision_updates=revision()-before)
                expected = (64 if kind == 'samples' else 32) if implicit else 1
                assert costs[kind][label]['revision_updates'] == expected
            finally:
                conn.set_progress_handler(None, 0)
                if implicit:
                    with conn.atomic():
                        for name in upgrade.NAMES:
                            conn.execute(f'DROP TRIGGER "{name}"')
    return costs


def _clear_spotify(conn):
    with conn.atomic():
        spotify_records.clear(conn, spotify_records.IMPORT)


def _remap(conn, rows):
    with conn.atomic():
        sample_identity.remap_files(conn, rows)
