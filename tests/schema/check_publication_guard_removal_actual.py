"""Rehearse five publication cutovers and complete writers on a private library."""
from contextlib import closing
from dataclasses import replace
import hashlib
import json
import time

import pytest
from fastapi.testclient import TestClient

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.recommendation_pools import RankingChange
from yt_playlist.composition.store import Store
from yt_playlist.composition import updatecheck
from yt_playlist.core.onboarding_progress import MAIN_PATH
from yt_playlist.core.migrations import migrate, regular
from yt_playlist.core.migrations import (
    remove_recommendation_publication_guards, remove_embedding_publication_guards,
    remove_vibe_calculation_guards, remove_served_impression_triggers, remove_classifier_retirement_triggers,
)
from yt_playlist.core.sql import in_placeholders
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.repos import embedding_file_references, embeddings, served_facts
from yt_playlist.repos.base import synchronized
from yt_playlist.repos.rec_ledger import IMPRESSION_FIELDS, RecLedgerRepo
from yt_playlist.web.app import create_app

CUTOVERS = (remove_recommendation_publication_guards, remove_embedding_publication_guards,
            remove_vibe_calculation_guards, remove_served_impression_triggers, remove_classifier_retirement_triggers)


def fingerprint(conn, table):
    digest, count = hashlib.sha256(), 0
    for row in conn.execute(f'SELECT * FROM {table} ORDER BY 1,2'):
        digest.update(repr(tuple(row)).encode() + b'\n')
        count += 1
    return count, digest.hexdigest()


@finalizer
@synchronized
def implicit_impressions(self, rows):
    """The former writer, with canonicalization performed by its AFTER INSERT trigger."""
    columns = (*IMPRESSION_FIELDS, *served_facts.FIELDS)
    with self.conn.atomic():
        self.conn.executemany('INSERT INTO rec_served_impressions(' + ','.join(columns) + ') VALUES ('
            + in_placeholders(columns) + ') ON CONFLICT(request_id,surface,rank) DO NOTHING',
            [(identity, *row, *facts) for identity, row, facts in rows])


def cost(conn, path, operation):
    conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    changes, steps = conn.total_changes, 0
    def progress():
        nonlocal steps
        steps += 100
        return 0
    conn.set_progress_handler(progress, 100)
    started = time.perf_counter()
    try:
        operation()
        elapsed = time.perf_counter() - started
    finally:
        conn.set_progress_handler(None, 0)
    wal = path.with_name(path.name + '-wal')
    return dict(seconds=elapsed, changed_rows=conn.total_changes-changes,
                vm_steps_rounded=steps, wal_bytes=wal.stat().st_size if wal.exists() else 0)


def test_actual_publication_cutovers_preservation_and_complete_writers(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    store = Store(path)
    changes = regular.CHANGES
    with closing(store.conn) as conn:
        with monkeypatch.context() as old:
            old.setattr(regular, 'CHANGES', changes[:324])
            store.init_schema()
        tables = ('recordings', 'track_sources', 'recording_aliases', 'recommendation_generations',
                  'recommendation_pools', 'recommendation_candidates', 'recommendation_generation_surfaces',
                  'recommendation_surface_pools', 'collection_file_writes',
                  'recording_embedding_files', 'artist_embedding_files', 'measurements', 'measurement_samples',
                  'sample_attributes', 'predictions', 'recording_vibes', 'rec_served_impressions',
                  'rec_musical_links', 'rec_musical_sources', 'settings')
        before = {table: fingerprint(conn, table) for table in tables}
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        first = changes[324]
        def interrupted(connection, context):
            first.apply(connection, context)
            raise RuntimeError('interrupted publication cutover')
        with monkeypatch.context() as trial:
            trial.setattr(regular, 'CHANGES', (*changes[:324], replace(first, apply=interrupted)))
            with pytest.raises(RuntimeError, match='interrupted publication cutover'):
                migrate(conn)
        counts = [conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]]
        assert counts == [199]
        for version, expected in zip(range(325, 330), (165, 157, 150, 148, 146), strict=True):
            with monkeypatch.context() as trial:
                trial.setattr(regular, 'CHANGES', changes[:version])
                migrate(conn)
            counts.append(conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0])
            assert counts[-1] == expected
            assert {table: fingerprint(conn, table) for table in tables} == before
            assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:324] == history
            assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        report.update(preserved=before, trigger_counts=counts, interrupted_upgrade_rollback=True)
        store.init_schema()
        report['restart'] = True

        keys = [row[0] for row in conn.execute('SELECT identity_key FROM recordings '
                                              'WHERE redirect_recording_id IS NULL ORDER BY id LIMIT 256')]
        assert len(keys) == 256
        served_costs = {}
        for implicit in (True, False):
            name = 'implicit' if implicit else 'repository'
            request = '2249-publication-' + name
            if implicit:
                with conn.atomic():
                    for sql in remove_served_impression_triggers.predecessor(()):
                        conn.execute(sql)
            try:
                with monkeypatch.context() as trial:
                    if implicit:
                        trial.setattr(RecLedgerRepo, 'insert_reserved_impressions', implicit_impressions)
                    served_costs[name] = cost(conn, path, lambda: store.rec_ledger.record_served_impressions(
                        request, 'explore', [{'identity_key': key, 'rank': i, 'score': .5}
                                             for i, key in enumerate(keys)], 10))
                assert conn.execute('SELECT count(*) FROM rec_served_impressions WHERE request_id=? '
                    'AND recording_id IS NOT NULL AND raw_identity_key=identity_key', (request,)).fetchone()[0] == 256
                served_costs[name]['offers'] = 256
            finally:
                if implicit:
                    with conn.atomic():
                        for trigger in remove_served_impression_triggers.NAMES:
                            conn.execute(f'DROP TRIGGER "{trigger}"')
        assert served_costs['repository']['changed_rows'] < served_costs['implicit']['changed_rows']
        report['complete_served_writer'] = served_costs

        embedding_costs = {}
        vectors = [(key, b'\0' * 4) for key in keys]
        # Both measured replacements must start from the same 256-owner cohort.
        # The captured library's larger training basis is outside the comparison.
        with conn.atomic():
            embeddings.publish(conn, 'rec_vectors', vectors, replace=True, model_version='2249-warmup')
        for implicit in (True, False):
            name = 'implicit' if implicit else 'repository'
            if implicit:
                with conn.atomic():
                    for sql in remove_embedding_publication_guards.predecessor(()):
                        conn.execute(sql)
            def publication():
                with conn.atomic():
                    embeddings.publish(conn, 'rec_vectors', vectors, replace=True,
                                       model_version='2249-publication-' + name)
            try:
                with monkeypatch.context() as trial:
                    if implicit:
                        trial.setattr(embedding_file_references, '_validate_publication', lambda *a, **k: None)
                    embedding_costs[name] = cost(conn, path, publication)
                assert embeddings.head(conn, 'rec_vectors') == ('2249-publication-' + name, 1)
                assert len(embeddings.rows(conn, 'rec_vectors')) == 256
            finally:
                if implicit:
                    with conn.atomic():
                        for trigger in remove_embedding_publication_guards.NAMES:
                            conn.execute(f'DROP TRIGGER "{trigger}"')
        report['complete_embedding_writer'] = embedding_costs

        slot = ('home', 'all', 'wheelhouse')
        recordings = store.recommendations.repository.recording_ids(keys)
        for start in (0, 128):
            changes = [RankingChange(recordings[key], index, .5)
                       for index, key in enumerate(keys[start:start + 128], start)]
            store.recommendations.revise_rankings(*slot, changes, evaluated_at=1000)
        pool = store.recommendations.pool(*slot)
        store.recommendations.revise_rankings(*slot, [RankingChange(recordings[keys[-1]], -1, 1.)],
                                              evaluated_at=1001)
        assert store.recommendations.pool(*slot)['id'] == pool['id']
        assert len(store.recommendations.ranks(*slot, keys)) == len(keys)
        report['preserved_list_after_single_recording_update'] = True
        store.init_schema()
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        report_file('publication-guard-removal-actual.json').write_text(json.dumps(report, indent=2)+'\n')
        print(json.dumps(report, sort_keys=True))


def test_actual_home_mix_tape_and_on_air_reads(monkeypatch, caplog):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(path)
    try:
        store.init_schema()
        # Earn access only in this disposable snapshot, as in the navigation check.
        store.onboarding_progress.record(time.time(), usable=MAIN_PATH, setup_complete=True)
        app = create_app(store, lambda: {}, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            report['routes'] = {}
            for route in ('/', '/?panel=directions&fragment=1', '/?panel=radio&fragment=1', '/radio/status'):
                response = client.get(route)
                report['routes'][route] = dict(status=response.status_code, bytes=len(response.content))
                assert response.status_code == 200
                if route == '/?panel=directions&fragment=1':
                    assert len(response.context['protos']) == 4
                if route == '/?panel=radio&fragment=1':
                    assert 'class="radio-home"' in response.text
        failures = [row.getMessage() for row in caplog.records if row.exc_info and row.name.startswith('yt_playlist')]
        report['failures'] = failures
        assert not failures, failures
    finally:
        store.conn.close()
        report_file('publication-surface-reads-actual.json').write_text(json.dumps(report, indent=2)+'\n')
