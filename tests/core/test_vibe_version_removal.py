"""Startup changes SQL only; workers clear labels without rewriting old facts."""
from contextlib import closing
from dataclasses import replace
import hashlib
import json
import sqlite3

import pytest

from tests.genre_catalog_support import bound_catalog
from tests.test_audio_vibes import sample
from yt_playlist.core import destination_schema, fao, vibe_model_files
from yt_playlist.composition import vibe_provenance
from yt_playlist.composition import vibe_models
from yt_playlist.core.evidence_ledger import canonical
from yt_playlist.core.migrations import migrate, regular, schema_bootstrap
from yt_playlist.core.migrations import action_history_retention, consolidate_schema_triggers
from yt_playlist.core.migrations import drop_dead_schema_columns, optimize_schema_views, query_index_cleanup
from yt_playlist.core.migrations import radio_command_retirement, retire_legacy_modes_and_mood_events
from yt_playlist.core.migrations import recommendation_policy_retirement
from yt_playlist.core.migrations import simplify_recommendation_publication, slow_sql_indexes
from yt_playlist.core.migrations import source_metadata_checked, vibe_version_removal
from yt_playlist.composition.store import Store
from yt_playlist.repos import vibe_score_labels


def predecessor(store, monkeypatch):
    conn = store.conn
    with conn.atomic():
        schema_bootstrap.install_release(conn, 1.)
    with monkeypatch.context() as old:
        old.setattr(regular, 'CHANGES', regular.CHANGES[:284])
        migrate(conn)
    store._bind_repositories()
    for video in ('original', 'target'):
        store.tracks.upsert_track(video, video, 'Artist')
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
    generation, staged = vibe_models.stage(conn, manifest)
    with closing(staged):
        staged.publish()
    receipt = vibe_model_files.receipt(generation, [], .01, .05)
    with conn.atomic():
        pid = conn.execute('INSERT INTO predictions(recording_id,vibe,score,support,kind,policy_version_id,'
            'predicted_at,model_generation,provenance_fingerprint,provenance_bytes,provenance_state) '
            "VALUES (?,'relax',.25,.5,'artist',?,4.,?,?,?,'ready')",
            (target, versions[0], bytes.fromhex(generation), hashlib.sha256(canonical(receipt)).digest(),
             len(canonical(receipt)))).lastrowid
        fao.write(vibe_provenance.directory(conn) / vibe_provenance.relative(pid),
                  canonical({'format': 1, 'calculations': {str(pid): receipt}}))
    return rid, mids, pid, receipt, manifest


def forbid_historical_files(*args, **kwargs):
    raise AssertionError('Startup opened or rewrote historical Vibe files')


@pytest.mark.parametrize('interrupted', [False, True])
def test_sql_only_upgrade_preserves_old_files_scores_and_labels(tmp_path, monkeypatch, interrupted):
    bound_catalog(monkeypatch)
    store = Store(tmp_path / 'installed.db')
    with closing(store.conn) as conn:
        rid, mids, pid, receipt, manifest = predecessor(store, monkeypatch)
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        links = list(map(tuple, conn.execute('SELECT * FROM measurement_samples ORDER BY measurement_id')))
        archive = vibe_models.directory(conn) / vibe_model_files.relative(receipt['generation'])
        provenance = vibe_provenance.directory(conn) / vibe_provenance.relative(pid)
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

        with monkeypatch.context() as no_files:
            no_files.setattr(vibe_model_files, 'read', forbid_historical_files)
            no_files.setattr(vibe_model_files, 'stage', forbid_historical_files)
            no_files.setattr(vibe_model_files.ModelWrite, 'publish', forbid_historical_files)
            no_files.setattr(vibe_provenance, '_read', forbid_historical_files)
            store.init_schema()
        assert (archive.read_bytes(), provenance.read_bytes()) == raw
        assert json.loads(fao.read(archive).bytes) == manifest
        assert [tuple(row) for row in conn.execute('SELECT id,score,input_digest FROM measurements ORDER BY id')] == [
            (mids[0], .25, 'same-excerpts'), (mids[1], .75, 'same-excerpts')]
        assert list(map(tuple, conn.execute('SELECT * FROM measurement_samples ORDER BY measurement_id'))) == links
        assert conn.execute('SELECT measurement_id FROM recording_vibes WHERE recording_id=?', (rid,)).fetchone()[0] == mids[1]
        current = vibe_provenance.read(conn, pid)
        assert current['inputs'] == [mids[0]]
        assert current['generation'] == receipt['generation']
        normalized = store.vibe_models.read(current['generation'])
        assert normalized['inputs'][0] == {key: value for key, value in manifest['inputs'][0].items()
                                           if key not in ('source', 'version')} | {'source': 'audio_measurement'}
        assert conn.execute("SELECT value FROM recordings,json_each(acousticbrainz_estimates) "
                            "WHERE key='relax'").fetchone()[0] == '[0.3519489107300503,"old-provider-code"]'
        assert not conn.execute('PRAGMA foreign_key_check').fetchone()
        for table, column in vibe_version_removal.LABELS.items():
            assert {row[1]: row[3] for row in conn.execute(f'PRAGMA table_info({table})')}[column] == 0
        assert conn.execute('SELECT count(*) FROM vibe_versions').fetchone()[0] == 2
        assert conn.execute('SELECT model_version_id FROM measurements WHERE id=?', (mids[1],)).fetchone()[0]
        store.init_schema()
        assert vibe_provenance.read(conn, pid) == current
        assert (archive.read_bytes(), provenance.read_bytes()) == raw


def test_clearing_labels_preserves_immutable_originals_and_current_work(tmp_path, monkeypatch):
    bound_catalog(monkeypatch)
    store = Store(tmp_path / 'installed.db')
    with closing(store.conn) as conn:
        rid, mids, pid, _receipt, _manifest = predecessor(store, monkeypatch)
        store.init_schema()
        before = list(map(tuple, conn.execute('SELECT id,score,support,source,input_digest,used_by_model '
                                               'FROM measurements ORDER BY id')))
        unused, predictions = vibe_score_labels.unused(conn, 1)
        assert unused == [mids[0]] and predictions == [pid]
        with conn.atomic():
            vibe_score_labels.retire(conn, [*unused, mids[1]], predictions, 1)
        assert conn.execute('SELECT model_version_id FROM measurements WHERE id=?', (mids[0],)).fetchone()[0] is None
        assert conn.execute('SELECT model_version_id FROM measurements WHERE id=?', (mids[1],)).fetchone()[0]
        assert conn.execute('SELECT policy_version_id FROM predictions WHERE id=?', (pid,)).fetchone()[0] is None
        for sql in ('UPDATE measurements SET score=.9 WHERE id=?',
                    "UPDATE measurements SET source='provider_measurement' WHERE id=?",
                    'UPDATE measurements SET used_by_model=0 WHERE id=?'):
            with pytest.raises(sqlite3.IntegrityError, match='immutable'), conn.atomic():
                conn.execute(sql, (mids[0],))
        assert list(map(tuple, conn.execute('SELECT id,score,support,source,input_digest,used_by_model '
                                           'FROM measurements ORDER BY id'))) == before


@pytest.mark.parametrize('applied', [285, 286])
def test_database_that_already_completed_old_cutover_still_opens(tmp_path, monkeypatch, applied):
    bound_catalog(monkeypatch)
    store = Store(tmp_path / 'already-converted.db')
    with closing(store.conn) as conn:
        document = destination_schema.definition()
        statements = retire_legacy_modes_and_mood_events.predecessor(document['destination_statements'])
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
            for sql in document['destination_seeds']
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
        assert not vibe_score_labels.available(conn)
        assert store.vibe_predictions.retire_labels(1) == 0
        store.init_schema()
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes'))) == history
