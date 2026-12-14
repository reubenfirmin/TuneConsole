"""Upgrades preserve calculated scores and evidence while removing obsolete labels."""
from contextlib import closing
from dataclasses import replace
from importlib import import_module
import hashlib
import json

import pytest

from tests.genre_catalog_support import bound_catalog
from tests.core.predecessor_catalog import seed_entry
from tests.vibe_upgrade_support import save_old_measured_vibe
from tests.test_audio_vibes import sample
from tests.core.test_repository_publication_guards_2249 import CUTOVERS as LATER_CUTOVERS
from yt_playlist.core import destination_schema, fao, vibe_model_files
from yt_playlist.composition import vibe_provenance
from yt_playlist.composition import vibe_models
from yt_playlist.core.evidence_ledger import canonical
from yt_playlist.core.migrations import migrate, regular, schema_bootstrap, vibe_file_layout
from yt_playlist.core.migrations import action_history_retention, consolidate_schema_triggers
from yt_playlist.core.migrations.schema_definition import _LEGACY_SEED_SETTINGS
from yt_playlist.core.migrations import audio_file_layout, metadata_file_layout
from yt_playlist.core.migrations import drop_dead_schema_columns, optimize_schema_views, query_index_cleanup
from yt_playlist.core.migrations import radio_command_retirement, retire_legacy_modes_and_mood_events
from yt_playlist.core.migrations import recommendation_policy_retirement, retire_recommendation_counters
from yt_playlist.core.migrations import remove_library_update_triggers
from yt_playlist.core.migrations import remove_recommendation_input_triggers
from yt_playlist.core.migrations import remove_playlist_and_playback_refresh_triggers
from yt_playlist.core.migrations import remove_feedback_write_triggers
from yt_playlist.core.migrations import remove_artist_credit_triggers
from yt_playlist.core.migrations import remove_vibe_accuracy_triggers
from yt_playlist.core.migrations import remove_vibe_evidence_triggers, remove_vibe_link_triggers, remove_album_evidence_triggers
from yt_playlist.core.migrations import remove_recovery_operation_triggers
from yt_playlist.core.migrations import remove_recovery_reference_triggers
from yt_playlist.core.migrations import remove_prepared_input_triggers
from yt_playlist.core.migrations import remove_native_queue_triggers
from yt_playlist.core.migrations import remove_sample_embedding_triggers
from yt_playlist.core.migrations import remove_catalog_refresh_triggers, remove_source_projection_triggers, remove_album_work_triggers
from yt_playlist.core.migrations import remove_recommendation_publication_guards, remove_embedding_publication_guards
from yt_playlist.core.migrations import remove_vibe_calculation_guards, remove_served_impression_triggers, remove_classifier_retirement_triggers
from yt_playlist.core.migrations import simplify_recommendation_publication, slow_sql_indexes
from yt_playlist.core.migrations import retire_credit_checkpoint, retire_vibe_labels
from yt_playlist.core.migrations import source_metadata_checked, vibe_version_removal
from yt_playlist.composition.store import Store


def predecessor_seeds(document):
    for sql in document['destination_seeds']:
        if sql.startswith('INSERT INTO "collection_file_writes" VALUES('):
            sql = 'INSERT INTO "collection_file_writes"(id,ownership_revision,selected) VALUES(0,4,0);'
        elif sql.startswith('INSERT INTO "rec_vibe_pending" VALUES('):
            sql = sql.replace(
                'INSERT INTO "rec_vibe_pending" VALUES(',
                'INSERT INTO "rec_vibe_pending"(position,group_key,revision,cursor,evidence_revision,accuracy_revision) VALUES(',
                1,
            ).removesuffix(',1,0);') + ');'
        yield sql
    for key, value in _LEGACY_SEED_SETTINGS.items():
        escaped = value.replace("'", "''")
        yield f'INSERT OR IGNORE INTO "settings" VALUES(\'{key}\',\'{escaped}\');'


def before_file_documents(statements):
    for change in reversed(regular.CHANGES[339:]):
        predecessor = getattr(import_module(change.apply.__module__), 'predecessor', None)
        if predecessor is not None:
            statements = predecessor(statements)
    return statements


def predecessor(store, monkeypatch):
    conn = store.conn
    with conn.atomic():
        schema_bootstrap.install_release(conn, 1.)
    with monkeypatch.context() as old:
        old.setattr(regular, 'CHANGES', regular.CHANGES[:284])
        migrate(conn)
    store._bind_repositories()
    for video in ('original', 'target'):
        seed_entry(conn, video, video, 'Artist')
    rid = store.tracks.recording_for_source('original')
    target = store.tracks.recording_for_source('target')
    captured = sample()
    captured['video_id'] = 'original'
    store.audio_vibes.save_sample(captured, 2.)
    with conn.atomic():
        versions = [conn.execute('INSERT INTO vibe_versions(value) VALUES (?)', (text,)).lastrowid
                    for text in ('first-score-code', 'second-score-code')]
        mids = [conn.execute('INSERT INTO measurements(recording_id,vibe,score,support,source,'
            'model_version_id,input_digest,measured_at,used_by_model) '
            "VALUES (?,'relax',?,1,'audio_measurement',?,'same-excerpts',3.,1)",
            (rid, score, version)).lastrowid for score, version in zip((.25, .75), versions)]
        conn.executemany('INSERT INTO measurement_samples VALUES (?,?)', [(mid, captured['id']) for mid in mids])
        conn.execute('INSERT INTO recording_vibes(recording_id,vibe,score,support,source,measurement_id,'
            "inputs_version_id) VALUES (?,'relax',.75,1,'audio_measurement',?,?)", (rid, mids[1], versions[1]))
        conn.execute('UPDATE recordings SET acousticbrainz_estimates=? WHERE id=?',
                     (json.dumps({'relax': [.3519489107300503, 'old-provider-code']}), target))
    manifest = {'format': 3, 'vibe': 'relax', 'configuration': {}, 'diagnostics': {}, 'inputs': [{
        'recording': rid, 'measurement': mids[0], 'artists': [], 'genre': None, 'album': None,
        'source': 'audio_measurement/first-score-code', 'version': 'first-score-code',
        'score': .25, 'support': 1., 'input_digest': 'same-excerpts'}]}
    generation = hashlib.sha256(canonical(manifest)).hexdigest()
    fao.write(vibe_models.directory(conn) / vibe_file_layout.hash_path(generation), canonical(manifest))
    receipt = vibe_model_files.receipt(generation, [], .01, .05)
    with conn.atomic():
        pid = conn.execute('INSERT INTO predictions(recording_id,vibe,score,support,kind,policy_version_id,'
            'predicted_at,model_generation,provenance_fingerprint,provenance_bytes,provenance_state) '
            "VALUES (?,'relax',.25,.5,'artist',?,4.,?,?,?,'ready')",
            (target, versions[0], bytes.fromhex(generation), hashlib.sha256(canonical(receipt)).digest(),
             len(canonical(receipt)))).lastrowid
        fao.write(vibe_provenance.directory(conn) / vibe_file_layout.chunk_path(pid // 128),
                  canonical({'format': 1, 'calculations': {str(pid): receipt}}))
    return rid, mids, pid, receipt, manifest


@pytest.mark.parametrize('interrupted', [False, True])
def test_upgrade_preserves_original_scores_and_prediction_evidence(tmp_path, monkeypatch, interrupted):
    bound_catalog(monkeypatch)
    store = Store(tmp_path / 'installed.db')
    with closing(store.conn) as conn:
        rid, mids, pid, receipt, manifest = predecessor(store, monkeypatch)
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        links = list(map(tuple, conn.execute('SELECT * FROM measurement_samples ORDER BY measurement_id')))
        archive = vibe_models.directory(conn) / vibe_file_layout.hash_path(receipt['generation'])
        provenance = vibe_provenance.directory(conn) / vibe_file_layout.chunk_path(pid // 128)
        raw = archive.read_bytes(), provenance.read_bytes()
        if interrupted:
            with monkeypatch.context() as failure:
                change = regular.CHANGES[284]
                def fail_cutover(connection, context):
                    change.apply(connection, context)
                    raise OSError('interrupted SQL cutover')
                failure.setattr(regular, 'CHANGES', (*regular.CHANGES[:284], replace(change, apply=fail_cutover),
                                                   *regular.CHANGES[285:]))
                with pytest.raises(OSError, match='interrupted'):
                    migrate(conn)
            assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version'))) == history
            assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1

            assert (archive.read_bytes(), provenance.read_bytes()) == raw
        store.init_schema()
        assert not archive.exists() and not provenance.exists()
        assert [tuple(row) for row in conn.execute('SELECT id,score,input_digest FROM measurements ORDER BY id')] == [
            (mids[0], .25, 'same-excerpts'), (mids[1], .75, 'same-excerpts')]
        assert list(map(tuple, conn.execute('SELECT * FROM measurement_samples ORDER BY measurement_id'))) == links
        assert conn.execute('SELECT measurement_id FROM recording_vibes WHERE recording_id=?', (rid,)).fetchone()[0] == mids[1]
        current = vibe_provenance.read(conn, pid)
        assert current['inputs'] == [mids[0]]
        assert current['generation'] != receipt['generation']
        normalized = store.vibe_models.read(current['generation'])
        assert normalized['format'] == 4
        assert current['generation'] == hashlib.sha256(canonical(normalized)).hexdigest()
        assert normalized['inputs'][0] == {key: value for key, value in manifest['inputs'][0].items()
                                           if key not in ('source', 'version')} | {'source': 'audio_measurement'}
        assert conn.execute('SELECT acousticbrainz_relax FROM recordings WHERE acousticbrainz_relax IS NOT NULL').fetchone()[0] == .3519489107300503
        assert not conn.execute('PRAGMA foreign_key_check').fetchone()
        for table, column in vibe_version_removal.LABELS.items():
            assert column not in {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='vibe_versions'").fetchone()
        store.init_schema()
        assert vibe_provenance.read(conn, pid) == current
        assert not archive.exists() and not provenance.exists()


def test_label_removal_rolls_back_and_preserves_mixed_scores_without_reprocessing(tmp_path, monkeypatch):
    bound_catalog(monkeypatch)
    store = Store(tmp_path / 'installed.db')
    with closing(store.conn) as conn:
        change = next(c for c in regular.CHANGES if c.name == retire_vibe_labels.NAME)
        document = destination_schema.definition()
        statements = retire_credit_checkpoint.predecessor(before_file_documents(document['destination_statements']))
        with conn.atomic():
            seeds = list(predecessor_seeds(document))
            schema_bootstrap.install(conn, vibe_version_removal.grooming(statements),
                                     seeds, document['regular_history'][:change.version-1], 1.)
        raw = json.dumps({'relax': [.72, 'old-provider'], 'cruise': .12345678901234568})
        with conn.atomic():
            rid = conn.execute("INSERT INTO recordings(identity_key,title,artist,acousticbrainz_estimates) "
                               "VALUES ('outside','Outside','Artist',?)", (raw,)).lastrowid
            save_old_measured_vibe(conn, rid, 'release', .6)
        pending_query = ('SELECT position,group_key,revision,cursor,evidence_revision,accuracy_revision '
                         'FROM rec_vibe_pending ORDER BY position')
        pending = list(map(tuple, conn.execute(pending_query)))

        def interrupted(connection, context):
            change.apply(connection, context)
            raise RuntimeError('interrupted label removal')

        with monkeypatch.context() as failure:
            failure.setattr(regular, 'CHANGES', (*regular.CHANGES[:change.version-1],
                                                 replace(change, apply=interrupted)))
            with pytest.raises(RuntimeError, match='interrupted label removal'):
                migrate(conn)
        assert conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == change.version-1
        assert conn.execute('SELECT acousticbrainz_estimates FROM recordings WHERE id=?', (rid,)).fetchone()[0] == raw
        assert conn.execute('SELECT model_version_id FROM measurements').fetchone()[0]
        store.init_schema()
        scores = conn.execute('SELECT acousticbrainz_relax,acousticbrainz_cruise FROM recordings WHERE id=?', (rid,)).fetchone()
        assert tuple(scores) == (.72, .12345678901234568)
        assert tuple(conn.execute('SELECT score,input_digest FROM measurements').fetchone()) == (.6, 'fixture-excerpts')
        assert list(map(tuple, conn.execute(pending_query))) == pending
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()


@pytest.mark.parametrize('applied', [285, 286])
def test_database_that_already_completed_old_cutover_still_opens(tmp_path, monkeypatch, applied):
    bound_catalog(monkeypatch)
    store = Store(tmp_path / 'already-converted.db')
    with closing(store.conn) as conn:
        document = destination_schema.definition()
        statements = retire_credit_checkpoint.predecessor(before_file_documents(document['destination_statements']))
        statements = audio_file_layout.predecessor(statements)
        statements = metadata_file_layout.predecessor(statements)
        for upgrade in reversed(LATER_CUTOVERS):
            statements = upgrade.predecessor(statements)
        for upgrade in (remove_classifier_retirement_triggers, remove_served_impression_triggers,
                        remove_vibe_calculation_guards, remove_embedding_publication_guards,
                        remove_recommendation_publication_guards):
            statements = upgrade.predecessor(statements)
        statements = remove_album_work_triggers.predecessor(statements)
        statements = remove_source_projection_triggers.predecessor(statements)
        statements = remove_catalog_refresh_triggers.predecessor(statements)
        statements = remove_sample_embedding_triggers.predecessor(statements)
        statements = remove_native_queue_triggers.predecessor(statements)
        statements = remove_prepared_input_triggers.predecessor(statements)
        statements = remove_recovery_reference_triggers.predecessor(statements)
        statements = remove_recovery_operation_triggers.predecessor(statements)
        statements = remove_album_evidence_triggers.predecessor(statements)
        statements = remove_vibe_link_triggers.predecessor(statements)
        statements = remove_vibe_evidence_triggers.predecessor(statements)
        statements = remove_vibe_accuracy_triggers.predecessor(statements)
        statements = remove_artist_credit_triggers.predecessor(statements)
        statements = remove_feedback_write_triggers.predecessor(statements)
        statements = remove_playlist_and_playback_refresh_triggers.predecessor(statements)
        statements = remove_recommendation_input_triggers.predecessor(statements)
        statements = remove_library_update_triggers.predecessor(statements)
        statements = retire_recommendation_counters.predecessor(statements)
        statements = retire_legacy_modes_and_mood_events.predecessor(statements)
        statements = simplify_recommendation_publication.predecessor(statements)
        statements = drop_dead_schema_columns.predecessor(statements)
        statements = optimize_schema_views.predecessor(statements)
        statements = consolidate_schema_triggers.predecessor(statements)
        # These installations predate the inline-provenance retirement too.
        # Restore its actual table and indexes before recording old history.
        served_indexes = ('ix_rec_served_pool', 'ix_rec_served_video_at')
        statements = tuple(
            recommendation_policy_retirement.IMPRESSION_REPLACEMENT.replace(
                'rec_served_impressions_replacement', 'rec_served_impressions')
            if sql.startswith('CREATE TABLE "rec_served_impressions" ') else sql
            for sql in statements
            if not any(sql.startswith(f'CREATE INDEX {name} ') for name in served_indexes)
        )
        statements += tuple(sql for sql in destination_schema.release_definition()['statements']
                            if any(sql.startswith(f'CREATE INDEX {name} ') for name in served_indexes))
        added_indexes = (*query_index_cleanup.ADDED_INDEXES, *slow_sql_indexes.ADDED_INDEXES,
                         'playlist_merge_dismissal_member_scope')
        added_tables = {'genre_catalog_state', 'genre_default_baseline',
                        'playlist_merge_dismissals', 'playlist_merge_dismissal_members'}
        statements = tuple(
            sql.replace(action_history_retention.NEW_WHEN, action_history_retention.OLD_WHEN, 1)
            if sql.startswith(f'CREATE TRIGGER {action_history_retention.TRIGGER} ') else sql
            for sql in statements
            if not (sql.startswith('CREATE TABLE ') and sql.split()[2].strip('"') in added_tables)
            if not any(sql.startswith(f'CREATE INDEX {idx} ') or sql.startswith(f'CREATE UNIQUE INDEX {idx} ')
                       for idx in added_indexes)
        )
        release_idx = {
            sql.split()[3 if sql.startswith('CREATE UNIQUE INDEX ') else 2].strip('"'): sql
            for sql in destination_schema.release_definition()['statements']
            if sql.startswith(('CREATE INDEX ', 'CREATE UNIQUE INDEX '))
        }
        statements = (*statements, *(release_idx[name] for name in query_index_cleanup.DROPPED_INDEXES))
        statements = source_metadata_checked.predecessor(
            vibe_version_removal.without_labels(statements))
        if applied == 285:
            statements = radio_command_retirement.predecessor(statements)
        seeds = [
            sql.replace(');', ',NULL);') if sql.startswith('INSERT INTO "vibe_definitions" VALUES(') else sql
            for sql in predecessor_seeds(document)
            if not sql.startswith('INSERT INTO "genre_catalog_state" ')
        ]
        with conn.atomic():
            schema_bootstrap.install(conn, statements, seeds,
                                     document['regular_history'][:applied], 2.)
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes')))
        store.init_schema()
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes WHERE version<=?', (applied,)))) == history
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes')))
        entry = store.tracks.upsert_track('song', 'Song', 'Artist')
        recording = store.tracks.catalog_subject(entry)['recording_id']
        from tests.audio_model_support import save_measured_vibe
        with conn.atomic():
            save_measured_vibe(conn, recording, 'relax', .6)
        assert store.vibe_predictions.fit_scores([store.tracks.identity_key_for_video('song')], 'relax')
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='vibe_versions'").fetchone()
        store.init_schema()
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes'))) == history
