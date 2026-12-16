"""Rehearse accuracy publication and retained reports on a private library."""
from contextlib import closing
import hashlib
import json
import time

import pytest

from tests.core.predecessor_catalog import seed_entry
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular
from yt_playlist.core.migrations import remove_vibe_accuracy_triggers as upgrade
from yt_playlist.repos.vibe_predictions import RETAIN_SECONDS
from yt_playlist.core.vibe_publication import PreparedVibes
from yt_playlist.rec import vibe_accuracy
from yt_playlist.rec.vibe_presets import PRESETS
from yt_playlist.repos import vibe_model_queries
from yt_playlist.repos.managed_file_retention import ManagedFileRetentionRepo
from yt_playlist.repos.vibe_models import VibeModelsRepo


def fingerprint(conn, table):
    digest, count = hashlib.sha256(), 0
    for row in conn.execute(f'SELECT * FROM {table} ORDER BY 1,2'):
        digest.update(repr(tuple(row)).encode() + b'\n')
        count += 1
    return count, digest.hexdigest()


def revision(conn):
    return conn.execute('SELECT accuracy_revision FROM rec_vibe_pending WHERE position=0').fetchone()[0]


def publication(conn, rid, count=128, *, source='audio_measurement', forecasts=True):
    mid = conn.execute('SELECT coalesce(max(id),0)+1 FROM measurements').fetchone()[0]
    pid = conn.execute('SELECT coalesce(max(id),0)+1 FROM predictions').fetchone()[0]
    plan = PreparedVibes([], [], [], [], [], set())
    plan.measurements = [(mid+i, rid, 'relax', .7, 1., source, f'2249-accuracy-{mid+i}', 20.)
                         for i in range(count)]
    if forecasts:
        plan.predictions = [(pid+i, rid, 'relax', .4, 1., None, 'artist', 10.+i/count)
                            for i in range(count)]
        plan.markers = [(pid+i, b'a'*32, 1, None) for i in range(count)]
    plan.publications = [(rid, 'relax', .7, 1., source, mid+count-1, None, None, None, None)]
    return plan


def test_actual_accuracy_cutover_complete_writes_and_retained_reports(monkeypatch):
    monkeypatch.setattr(regular, 'CHANGES', regular.CHANGES[:313])
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    store = Store(path)
    with closing(store.conn) as conn:
        with monkeypatch.context() as old:
            old.setattr(regular, 'CHANGES', regular.CHANGES[:312])
            store.init_schema()
        tables = ('measurements', 'predictions', 'recording_vibes', 'vibe_definitions',
                  'collection_file_writes', 'rec_vibe_pending', 'settings', 'recordings', 'track_sources')
        before = {table: fingerprint(conn, table) for table in tables}
        saved = {vibe: store.vibe_models.accuracy.read(vibe) for vibe in PRESETS}
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
        migrate(conn)
        remaining = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
        assert triggers - remaining == set(upgrade.NAMES)
        assert (len(triggers), len(remaining)) == (292, 283)
        assert {table: fingerprint(conn, table) for table in tables} == before
        assert {vibe: store.vibe_models.accuracy.read(vibe) for vibe in PRESETS} == saved
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:-1] == history
        report['preserved'] = before
        report['trigger_count'] = dict(before=len(triggers), after=len(remaining))

        costs, recordings = {}, []
        for implicit in (True, False):
            name = 'implicit' if implicit else 'explicit'
            source = f'2249-accuracy-{name}'
            # C308 retired the saved-source trigger. Seed its projection alongside the
            # source without running current listening and alias writers on C313.
            entry = seed_entry(conn, source, f'Accuracy trial {name}', '2249 accuracy artist')
            with conn.atomic():
                rid = conn.execute(
                    'UPDATE recordings SET has_saved_source=1 WHERE id=('
                    'SELECT recording_id FROM track_sources WHERE id=? AND library_origin IS NOT NULL) '
                    'RETURNING id', (entry,)).fetchone()[0]
            recordings.append(rid)
            plan = publication(conn, rid)
            if implicit:
                with conn.atomic():
                    for sql in upgrade.predecessor(()):
                        conn.execute(sql)
            prior, writes, steps = revision(conn), conn.total_changes, 0
            def progress():
                nonlocal steps
                steps += 100
                return 0
            conn.set_progress_handler(progress, 100)
            started = time.perf_counter()
            try:
                with monkeypatch.context() as trial:
                    if implicit:
                        trial.setattr(vibe_model_queries, 'accuracy_changed', lambda _conn: None)
                    store.vibe_predictions.repository.publish_prepared(plan)
                costs[name] = dict(seconds=time.perf_counter()-started, changed_rows=conn.total_changes-writes,
                                   vm_steps_rounded=steps, revision_updates=revision(conn)-prior,
                                   measurements=128, forecasts=128)
                assert costs[name]['revision_updates'] == (256 if implicit else 1)
                assert tuple(conn.execute('SELECT score,support,source,measurement_id FROM recording_vibes '
                    "WHERE recording_id=? AND vibe='relax'", (rid,)).fetchone()) == (.7, 1., 'audio_measurement', plan.measurements[-1][0])
            finally:
                conn.set_progress_handler(None, 0)
                if implicit:
                    with conn.atomic():
                        for name in upgrade.NAMES:
                            conn.execute(f'DROP TRIGGER "{name}"')
        report['complete_writer_costs'] = costs
        rows = {row[0]: row for row in store.vibe_predictions.repository.accuracy_observations('relax')}
        assert [rows[rid][1:] for rid in recordings] == [(.7, 20., .4, .4, 2)] * 2
        with conn.atomic():
            outside = conn.execute("INSERT INTO recordings(identity_key,title,artist) "
                "VALUES ('2249-accuracy-outside','Accuracy outside','2249 accuracy artist')").lastrowid
        store.vibe_predictions.repository.publish_prepared(publication(conn, outside, count=2))
        assert outside not in {row[0] for row in store.vibe_predictions.repository.accuracy_observations('relax')}
        state = vibe_accuracy.prepare(store)
        assert state.revision is not None and not state.pending
        saved = store.vibe_models.accuracy.read('relax')
        for rid in recordings:
            assert saved['prediction_checks'][str(rid)]['prediction'] == .4
            assert saved['prediction_checks'][str(rid)]['earlier'] == .4
        assert str(outside) not in saved['prediction_eligible']
        prior = revision(conn)
        assert store.vibe_predictions.repository.retire_history(RETAIN_SECONDS+100, plan.predictions[0][0]-1) == (128, plan.predictions[-1][0])
        assert revision(conn) == prior+1
        vibe_accuracy.prepare(store, state)
        assert store.vibe_models.accuracy.read('relax') == saved

        prior = revision(conn)
        store.vibe_predictions.repository.publish_prepared(PreparedVibes([], [], [], [], [], set()))
        store.vibe_predictions.repository.publish_prepared(publication(conn, recordings[-1], count=1,
            source='provider_measurement', forecasts=False))
        assert revision(conn) == prior
        before = {table: fingerprint(conn, table) for table in tables}
        def abort(connection):
            connection.execute('UPDATE rec_vibe_pending SET accuracy_revision=accuracy_revision+1 WHERE position=0')
            raise RuntimeError('abort')
        with monkeypatch.context() as failure:
            failure.setattr(vibe_model_queries, 'accuracy_changed', abort)
            with pytest.raises(RuntimeError, match='abort'):
                store.vibe_predictions.repository.publish_prepared(publication(conn, recordings[-1], count=2))
        assert {table: fingerprint(conn, table) for table in tables} == before

        files = VibeModelsRepo(store)
        pending = [files.reserve_file('a'*64, 50), files.reserve_file('b'*64, 50)]
        prior = revision(conn)
        files.complete_file(pending[0], 'a'*64, 50)
        assert revision(conn) == prior+1
        receipts = [row[0] for row in conn.execute("SELECT id FROM collection_file_writes WHERE kind='vibe-model' "
            'AND CAST(owner_id AS INTEGER) IN (?,?)', pending)]
        assert ManagedFileRetentionRepo(store).delete_pending_receipts(receipts) == 1
        assert revision(conn) == prior+2
        assert files.file_reference('a'*64) == pending[0]
        assert files.delete_files(pending) == 1
        assert revision(conn) == prior+3
        report['reports_scope_retention_noop_rollback_and_cleanup'] = True
        store.init_schema()
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        report['restart_and_foreign_keys'] = True
        report_file('vibe-accuracy-repository-updates-actual.json').write_text(json.dumps(report, indent=2)+'\n')
        print(json.dumps(report, sort_keys=True))
