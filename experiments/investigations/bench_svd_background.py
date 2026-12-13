"""Opt-in full SVD benchmark on a disposable copy of the saved library.

./experiments/run.py investigate bench_svd_background.py -s
Recurring full-fit/generation/refresh acceptance stays in tests/bench_svd_background.py.
TUNECONSOLE_BENCH_DB overrides the development database. Each measurement runs
in a fresh interpreter, with production's one-thread numerical limit. The source
is opened read-only; schema changes and vector publication affect only the copy.
"""
import asyncio
from contextlib import closing
import faulthandler
from functools import wraps
import gc
import json
import os
from pathlib import Path
import resource
import sqlite3
import subprocess
import sys
import threading
import time
from unittest.mock import patch

import httpx
import numpy as np
import pytest
from threadpoolctl import threadpool_info

from tests.library_image.schema_coordinates import read_schema
from yt_playlist.core.numerics import limit_native_threads
from yt_playlist.core import db_diagnostics, db_snapshot
from yt_playlist.core.db_snapshot import ReadSnapshot
from yt_playlist.core.db_revisions import Revisions
from yt_playlist.composition.store import Store
from yt_playlist.repos.model_state import ArtistModelUpdate, RecordingModelUpdate
from yt_playlist.composition import mode_composition, model_composition
from yt_playlist.controllers.rec_model import RecommendationModel
from yt_playlist.rec import embedding_training as training, trend_rollups
from yt_playlist.rec import group_ranking
from yt_playlist.composition.vibe_readiness_pass import ReadinessPass
from yt_playlist.repos import research_benchmarks as storage
from yt_playlist.core import sqlite_lifecycle
from yt_playlist.util.matching import identity_key
from yt_playlist.web.app import create_app


class LockProbe:
    """Record outer serving-lock holds on the fitting thread, excluding checkpoint time."""
    def __init__(self, lock):
        self.lock = lock
        self.owner = None
        self.local = threading.local()
        self.holds = []

    @property
    def held_by_current_thread(self):
        return self.lock.held_by_current_thread

    def __enter__(self):
        self.lock.__enter__()
        depth = getattr(self.local, 'depth', 0)
        if not depth:
            self.local.started = (time.monotonic(), time.thread_time())
        self.local.depth = depth + 1
        return self

    def __exit__(self, *args):
        self.local.depth -= 1
        if not self.local.depth and threading.get_ident() == self.owner:
            wall, cpu = self.local.started
            self.holds.append({'wall_s': time.monotonic() - wall, 'cpu_s': time.thread_time() - cpu})
        self.lock.__exit__(*args)


def measure(path, *, full_generation=False, refresh=None, projection=None, inline_checkpoint=False):
    limit_native_threads()
    store = Store(path)
    store.init_schema()
    # A partial/unchanged refresh starts from a compatible, up-to-date model on the disposable
    # copy. This warm-up is excluded from the measured background task and contention probes.
    if refresh:
        assert model_composition.preparation(store).rebuild(time.time()) is not None
        if refresh == 'partial':
            title, artist = 'Publication probe song', 'Publication probe artist'
            # Discovery ignores album genre hints. Pick a decade the fitted encoder knows.
            year = next(year for _, year in store.rec_query.track_content().values() if year)
            store.discovery.upsert_discovered_track(identity_key(title, artist), 'publication-probe',
                title, artist, '', None, None, year, None, time.time())
    lock_probe = LockProbe(store._lock)
    store._lock = lock_probe
    app = create_app(store, lambda: {}, background_work=False)
    stages = {}
    active_stage = "starting"
    collections = []
    collecting = None

    def observe_collection(phase, info):
        nonlocal collecting
        if phase == 'start':
            collecting = time.monotonic()
        elif collecting is not None:
            end = time.monotonic()
            if end - collecting >= .01:
                collections.append((collecting, end, info['generation']))
            collecting = None

    scale = 1 if sys.platform == "darwin" else 1024
    baseline = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale

    def timed(name, target):
        @wraps(target)
        def run(*args, **kwargs):
            nonlocal active_stage
            if lock_probe.owner is not None and threading.get_ident() != lock_probe.owner:
                return target(*args, **kwargs)
            previous = active_stage
            active_stage = name
            started, cpu = time.monotonic(), time.thread_time()
            try:
                return target(*args, **kwargs)
            finally:
                stages[name] = {"wall_s": time.monotonic() - started,
                                "cpu_s": time.thread_time() - cpu}
                active_stage = previous
        return run

    # Wrap the production operations without replacing their inputs or math.
    training.cooc_matrix = timed("cooccurrence", training.cooc_matrix)
    training.positive_pmi = timed("ppmi", training.positive_pmi)
    np.linalg.qr = timed("qr", np.linalg.qr)
    np.linalg.svd = timed("svd", np.linalg.svd)
    db_diagnostics.DiagnosticConnection.commit = timed('commit', db_diagnostics.DiagnosticConnection.commit)
    db_snapshot.checkpoint_wal = timed('checkpoint', db_snapshot.checkpoint_wal)
    Revisions.capture = timed('revision_capture', Revisions.capture)
    RecommendationModel.prepare_training_changes = timed('vector_comparison', RecommendationModel.prepare_training_changes)
    RecommendationModel.publish_training_generation = timed('vector_writes', RecommendationModel.publish_training_generation)
    metadata = {"method": "svd", "native_threads": [
        {"api": lib["internal_api"], "threads": lib["num_threads"]}
        for lib in threadpool_info()]}
    if full_generation or refresh or projection:
        # Only the disposable backup is changed. Force all model spaces and modes
        # through production preparation/publication, including unchanged inputs.
        if full_generation:
            store.rec_model.publish_model_state(recording=RecordingModelUpdate(fit_fingerprint=None, input_fingerprint=None),
                                                artist=ArtistModelUpdate(fit_fingerprint=None))
        original_publish = ReadSnapshot.publish

        def publish(snapshot, target, **options):
            options['defer_checkpoint'] = not inline_checkpoint
            return original_publish(snapshot, target, **options)

        ReadSnapshot.publish = timed("publication", publish)
        ReadSnapshot.publish_ordered = timed("ordered_publication", ReadSnapshot.publish_ordered)
        metadata["method"] = (f'{projection} projection' if projection else
                              f'{refresh or "complete"} production model generation')
        metadata['inline_checkpoint'] = inline_checkpoint

    def fit():
        lock_probe.owner = threading.get_ident()
        limit_native_threads()
        started, cpu = time.monotonic(), time.thread_time()
        if projection:
            build = {'trends': trend_rollups.build, 'bundles': mode_composition.scheduled}[projection]
            prepared = timed('projection', build)(store, float(os.environ.get('TUNECONSOLE_BENCH_NOW', time.time())))
            metadata.update(published=prepared is not None, tracks=store.rec_model.rec_vectors_count(),
                            background_wall_s=time.monotonic() - started,
                            background_cpu_s=time.thread_time() - cpu)
            return
        if full_generation or refresh:
            updated = False
            prepared = timed("full_generation", model_composition.preparation(store).rebuild)(time.time())
            if full_generation and prepared is not None:
                at = time.time()
                timed("recordings", mode_composition.scheduled)(store, at)
                timed("groups", group_ranking.GroupPass().run)(store, at)
                timed("vibe", ReadinessPass().run)(store, at)
                with store.read_view() as reader:
                    updated = reader.conn.execute("""SELECT count(DISTINCT c.recording_id)
                        FROM recommendation_candidates c JOIN recommendation_pools p ON p.id=c.pool_id
                        WHERE c.evaluated_at=? AND p.surface IN ('home','fresh')""", (at,)).fetchone()[0]
                    metadata['updated_recordings'] = updated
                    for surface, lane in [('home', 'explore'), ('fresh', 'fresh'), ('radio', 'membership')]:
                        assert reader.recommendations.candidate_page(surface, 'all', lane, limit=20)['tracks']
                    assert reader.recommendations.repository.vibe_index()
            metadata.update(published=prepared is not None,
                            tracks=store.rec_model.rec_vectors_count(),
                            vector_spaces=sorted(prepared["vectors"]) if prepared else [],
                            published_modes=bool(updated),
                            vector_changes={table: {'upserts': len(delta.upserts), 'removed': len(delta.removed)}
                                            for table, delta in prepared['vector_changes'].items()} if prepared else {},
                            background_wall_s=time.monotonic() - started,
                            background_cpu_s=time.thread_time() - cpu)
            return
        with store.read_snapshot() as snapshot:
            reader = snapshot.store
            dim = int(reader.settings.get_setting("rec_dim") or training.DIM)
            baskets = timed("basket_loading", reader.rec_evidence.rec_baskets)()
            weights = (training.cooc_weights(reader.rec_query.play_counts())
                       if reader.settings.get_setting("rec_cooc_weighting") == "1" else None)
            metadata.update(dim=dim, baskets=len(baskets),
                            memberships=sum(map(len, baskets)),
                            largest_basket=max(map(len, baskets), default=0), weighted=weights is not None,
                            configured_method=reader.settings.get_setting("rec_embed_method") or "svd")
            keys, vectors = timed("full_fit", training.build_vectors_from_baskets)(
                baskets, dim=dim, method="svd", weights=weights)
            metadata["tracks"] = len(keys)
            rows = timed("serialization", lambda: [
                (key, vectors[i].tobytes()) for i, key in enumerate(keys)])()
            changes = reader.rec_model.prepare_training_changes({'rec_vectors': rows})
            metadata['vector_changes'] = {table: {'upserts': len(delta.upserts), 'removed': len(delta.removed)}
                                          for table, delta in changes.items()}
            metadata["published"] = timed("publication", snapshot.publish_ordered)(
                lambda: store.rec_model.publish_training_generation(changes))
        metadata.update(background_wall_s=time.monotonic() - started,
                        background_cpu_s=time.thread_time() - cpu)

    async def exercise():
        lag, reads = [], []
        # Separate first-use template/route setup from contention caused by the fit.
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1") as client:
            baseline_home = []
            for _ in range(3):
                before = time.monotonic()
                response = await client.get("/home/cards")
                assert response.status_code == 200
                baseline_home.append(time.monotonic() - before)
            metadata.update(cold_home_ms=baseline_home[0] * 1000,
                            baseline_home_max_ms=max(baseline_home[1:]) * 1000)
        task = asyncio.create_task(asyncio.to_thread(fit))

        async def probe_home():
            latencies = []
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://127.0.0.1") as client:
                while True:
                    before = time.monotonic()
                    response = await client.get("/home/cards")
                    assert response.status_code == 200
                    latencies.append(time.monotonic() - before)
                    if task.done():
                        break
                    await asyncio.sleep(0.1)
            return latencies

        async def probe_database():
            def count_vectors():
                started = time.monotonic()
                store.rec_model.rec_vectors_count()
                return started, time.monotonic()

            worst = -1
            while True:
                observed_stage = active_stage
                before = time.monotonic()
                started, finished = await asyncio.to_thread(count_vectors)
                after = time.monotonic()
                reads.append((after - before, observed_stage))
                if after - before > worst:
                    worst = after - before
                    metadata['slowest_read_ms'] = {
                        'dispatch': (started - before) * 1000,
                        'count': (finished - started) * 1000,
                        'resume': (after - finished) * 1000,
                    }
                if task.done():
                    break
                await asyncio.sleep(0.01)

        home_task = asyncio.create_task(probe_home())
        read_task = asyncio.create_task(probe_database())
        worst = 0
        while not task.done():
            starting_stage = active_stage
            deadline = time.monotonic() + 0.01
            await asyncio.sleep(0.01)
            observed_stage = active_stage
            resumed = time.monotonic()
            pause = max(0, resumed - deadline)
            lag.append((pause, observed_stage))
            if pause > worst:
                worst = pause
                metadata['worst_pause'] = dict(
                    started_in=starting_stage, resumed_in=observed_stage,
                    collections=[dict(generation=g, ms=(end-start)*1000)
                                 for start, end, g in collections if end > deadline-.01 and start < resumed])
        try:
            await task
        finally:
            # Both probes can still be using the store when a fit fails.
            home, _ = await asyncio.gather(home_task, read_task)
        metadata.update(
            event_loop_samples=len(lag), foreground_reads=len(reads),
            home_requests=len(home),
            home_p99_ms=float(np.percentile(home, 99)) * 1000,
            home_max_ms=max(home) * 1000,
            event_loop_p99_ms=float(np.percentile([x[0] for x in lag], 99)) * 1000,
            event_loop_max_ms=max(x[0] for x in lag) * 1000,
            event_loop_worst_stage=max(lag)[1],
            foreground_read_p99_ms=float(np.percentile([x[0] for x in reads], 99)) * 1000,
            foreground_read_max_ms=max(x[0] for x in reads) * 1000,
            foreground_read_worst_stage=max(reads)[1])

    try:
        gc.callbacks.append(observe_collection)
        try:
            asyncio.run(exercise())
        finally:
            gc.callbacks.remove(observe_collection)
        metadata['longest_collection_ms'] = max((b-a for a, b, _ in collections), default=0)*1000
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale
        metadata.update(peak_rss_mib=peak / 2**20,
                        incremental_peak_mib=(peak - baseline) / 2**20, stages=stages,
                        serving_lock_holds=lock_probe.holds,
                        serving_lock_max_ms=max((h['wall_s'] for h in lock_probe.holds), default=0) * 1000)
        return metadata
    finally:
        store.conn.close()


def _saved_library_source():
    return Path(os.environ.get('TUNECONSOLE_BENCH_DB',
                               str(Path.home() / '.local/share/yt-playlist/state.db')))


def _backup_library(source, destination):
    if not source.exists():
        pytest.skip("No saved library; set TUNECONSOLE_BENCH_DB")
    started = time.monotonic()
    import shutil
    from types import SimpleNamespace
    from tests.prepared_fixture_support import PreparedTemplate, coordinates, roots
    from tests.file_custody_support import retained_readers
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
        reader.row_factory = sqlite3.Row
        sqlite_lifecycle.enable_query_only(reader)
        # Pin a WAL read transaction: a busy live writer otherwise keeps restarting
        # SQLite's paged backup, which can take arbitrarily long to finish.
        with retained_readers(reader):
            sqlite_lifecycle.begin_read(reader)
            source_schema = read_schema(reader)["schema"]
            # Old action exports may retain an absolute human export name.
            # Only retained_filename is the physical file coordinate.
            logical = {('action_backups', 'filename')}
            ordinary = tuple((table, column, filename)
                for table, column, filename in coordinates(reader)
                if (table.strip('"'), column.strip('"')) not in logical)
            files = roots(reader)
            external = []
            for _table, _column, filename in ordinary:
                path = Path(filename)
                if any(path.is_relative_to(root) for root in files.values()):
                    continue
                # A supported installed copy can keep file custody in its
                # previous compaction tree. Match that finite domain's root;
                # arbitrary external filenames still fail admission.
                matches = [(len(parent.parts), name, path.relative_to(parent))
                    for name, root in files.items() for parent in path.parents
                    if (parent.name.endswith(root.name[len(source.name):])
                        if root.name.startswith(source.name + '.') else parent.name == root.name)]
                assert matches, 'Unmanaged benchmark file coordinate: ' + filename
                _depth, name, relative = max(matches)
                external.append((filename, name, relative))
            template = PreparedTemplate(SimpleNamespace(conn=reader), files, ordinary, {}, None, None)
            target = Store(destination)
            try:
                # These are disposable fixture bytes, not a recovery-acceptance
                # export. Reuse private cloning and coordinate relocation instead
                # of publishing and restoring every immutable file twice.
                # The source snapshot's lifetime fences keep committed files
                # alive; concurrent publishers' private streams are not inputs.
                template.restore(target, ignore=shutil.ignore_patterns('.fao-pending-*', '.fao-restore-*'),
                                 external_files=external)
            finally:
                target.conn.close()
    return {'backup_s': time.monotonic() - started, 'source_schema': source_schema,
            'clone_method': 'private-byte-copies', 'file_domains': sorted(files)}


def _saved_library_run(tmp_path, *, full_generation=False, refresh=None, projection=None, inline_checkpoint=False):
    from tests.library_image.fixtures import benchmark_library
    destination = tmp_path / "library.db"
    destination, backup = benchmark_library(_saved_library_source(), destination)
    # Upgrade only the disposable copy. Keep one-time migrations outside the
    # recurring generation budget and start measurement in a fresh process.
    started = time.monotonic()
    setup = Store(destination)
    try:
        setup.init_schema()
    finally:
        setup.conn.close()
    backup['schema_setup_s'] = time.monotonic() - started
    print(json.dumps(backup), flush=True)
    command = [sys.executable, str(Path(__file__).resolve()), str(destination)]
    if full_generation:
        command.append("--full-generation")
    if refresh:
        command.append(f'--refresh={refresh}')
    if projection:
        command.append(f'--projection={projection}')
    if inline_checkpoint:
        command.append('--inline-checkpoint')
    try:
        child = subprocess.run(command, capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired as exc:
        print((exc.stderr or b'').decode(errors='replace'), flush=True)
        raise
    assert child.returncode == 0, child.stderr
    result = json.loads(child.stdout)
    result.update(backup)
    report = Path(os.environ.get("TUNECONSOLE_BENCH_REPORT", str(tmp_path / "svd-background.json")))
    report.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({"report": str(report), **result}), flush=True)
    assert result["published"]
    assert result["tracks"] > 0
    assert result["foreground_reads"] > 0
    assert result["home_requests"] > 0
    assert all(lib["threads"] == 1 for lib in result["native_threads"])
    if full_generation:
        assert result["vector_spaces"] == sorted([
            "rec_vectors", "rec_content_vectors", "rec_discovered_content_vectors",
            "rec_artist_vectors", "rec_artist_content_vectors"])
        assert result["published_modes"]
    if refresh == 'unchanged':
        assert result['vector_spaces'] == []
        assert result['vector_changes'] == {}
        assert not result['published_modes']
    if refresh == 'partial':
        assert 'rec_vectors' not in result['vector_spaces']
        assert 'rec_discovered_content_vectors' in result['vector_spaces']
    # Catch accidentally running training on the event loop. Full-generation
    # publication latency is reported above; it has no agreed 250 ms budget.
    assert result["event_loop_max_ms"] < 250
    if not full_generation and not refresh and not projection:
        assert result["foreground_read_max_ms"] < 250
    return result


@pytest.mark.parametrize('projection', ['trends', 'bundles'])
def test_compare_saved_library_projection_publications(tmp_path, monkeypatch, projection):
    """Compare ordinary publications with concurrent Home/DB reads and unchanged inputs."""
    frozen = tmp_path / 'frozen.db'
    _backup_library(_saved_library_source(), frozen)
    monkeypatch.setenv('TUNECONSOLE_BENCH_DB', str(frozen))
    monkeypatch.setenv('TUNECONSOLE_BENCH_NOW', str(time.time()))
    results = []
    # Each child gets a fresh backup of the same database and uses the same calculation time.
    for inline in (True, False, False, True):
        result = _saved_library_run(tmp_path, projection=projection, inline_checkpoint=inline)
        results.append({'path': 'inline' if inline else 'deferred', **result})
    report = tmp_path / f'projection-{projection}.json'
    report.write_text(json.dumps(results, indent=2) + '\n')
    print(json.dumps({'projection': projection, 'report': str(report), 'results': results}), flush=True)


@pytest.mark.parametrize('scenario', ['full', 'partial', 'unchanged'])
def test_compare_saved_library_publication_boundaries(tmp_path, monkeypatch, scenario):
    """Attribute publication cost using matched saved-library payloads and writer APIs.

    This is a diagnostic comparison, not a new latency acceptance threshold. All
    writes affect a disposable backup. The old writer bodies still present in
    RecModelRepo match HEAD's delete/insert/commit implementations.
    """
    destination = tmp_path / "publication.db"
    _backup_library(_saved_library_source(), destination)
    store = Store(destination)
    store.init_schema()
    try:
        with store.read_snapshot() as snapshot:
            reader = snapshot.store
            content = reader.rec_model.content_generation()
            vectors = {
                "rec_vectors": reader.rec_model.get_rec_vectors(),
                "rec_content_vectors": content["library"],
                "rec_discovered_content_vectors": content["discovered"],
                "rec_artist_vectors": reader.rec_model.get_rec_artist_vectors(),
                "rec_artist_content_vectors": reader.rec_model.get_rec_artist_content_vectors(),
            }
            settings = storage.recording_generation_settings(reader.conn)
            modes = reader.modes.list_modes()
        now = time.time()
        mode_rows = [
            (m["mode_id"], m["label"], json.dumps(m["families"]), m["centroid"].tobytes(),
             m["size"], json.dumps(m["rep_keys"]), m["first_seen"], now, m["space"])
            for m in modes]
        results = []
        lock_probe = LockProbe(store._lock)
        lock_probe.owner = threading.get_ident()
        store._lock = lock_probe

        def call(stages, name, target):
            wall, cpu = time.monotonic(), time.thread_time()
            try:
                return target()
            finally:
                stages[name] = {"wall_s": time.monotonic() - wall,
                                "cpu_s": time.thread_time() - cpu}

        def prior(stages):
            call(stages, "collaborative", lambda: store.rec_model.replace_rec_vectors(vectors["rec_vectors"]))
            call(stages, "content_pair", lambda: store.rec_model.publish_content_generation(
                vectors["rec_content_vectors"], vectors["rec_discovered_content_vectors"],
                content["model"], content["revision"], content["inputs"],
                store.rec_model.recording_state().generation))
            call(stages, "artist_collaborative", lambda: store.rec_model.replace_rec_artist_vectors(
                vectors["rec_artist_vectors"]))
            call(stages, "artist_content", lambda: store.rec_model.replace_rec_artist_content_vectors(
                vectors["rec_artist_content_vectors"]))
            call(stages, "modes", lambda: store.modes.replace_modes(modes, [], now))

        # Perturb the least significant mantissa bit of serialized float32 vectors only on
        # this disposable database. Both writers receive the exact same target bytes. This
        # isolates full/partial/no-op write costs without changing production fitting math.
        def changed(blob):
            return bytes([blob[0] ^ 1]) + blob[1:] if blob else blob

        if scenario == 'full':
            payload = {table: [(key, changed(blob)) for key, blob in rows]
                       for table, rows in vectors.items()}
        elif scenario == 'partial':
            table = next((table for table, rows in vectors.items() if rows), None)
            if table is None:
                pytest.skip('No saved model vectors')
            rows = vectors[table]
            payload = {table: [(rows[0][0], changed(rows[0][1])), *rows[1:]]}
        else:
            payload = vectors

        active_stages = {}
        original_commit = db_diagnostics.DiagnosticConnection.commit
        original_checkpoint = db_snapshot.checkpoint_wal
        original_capture = Revisions.capture
        monkeypatch.setattr(db_diagnostics.DiagnosticConnection, 'commit',
            lambda conn: call(active_stages, 'commit', lambda: original_commit(conn)))
        monkeypatch.setattr(db_snapshot, 'checkpoint_wal',
            lambda path: call(active_stages, 'checkpoint', lambda: original_checkpoint(path)))
        monkeypatch.setattr(Revisions, 'capture',
            lambda revisions: call(active_stages, 'revision_capture', lambda: original_capture(revisions)))

        def atomic(stages, optimized):
            revision = store.rec_refresh.revision()
            with store.read_snapshot() as snapshot:
                changes = call(stages, 'vector_comparison',
                               lambda: snapshot.store.rec_model.prepare_training_changes(payload))
                stages['vector_changes'] = {table: {'upserts': len(delta.upserts), 'removed': len(delta.removed)}
                                            for table, delta in changes.items()}

                def publish():
                    call(stages, 'vectors', lambda: store.rec_model.publish_training_generation(changes)
                         if optimized else storage.replace_generation_vectors(store.conn, payload))
                    call(stages, "settings", lambda: store.settings.publish_values(settings))
                    call(stages, "modes", lambda: store.modes.publish_generation(mode_rows, []))
                    call(stages, "acknowledge", lambda: store.rec_refresh.acknowledge(revision))
                assert call(stages, 'complete_publication', lambda: snapshot.publish(
                    publish, defer_checkpoint=optimized))

        # Alternate order so a single cold first write does not decide the result.
        for optimized in (False, True, True, False):
            active_stages = {}
            prior({})  # Restore exactly the same starting rows/settings/modes before each trial.
            lock_probe.holds.clear()
            stages = active_stages = {}
            atomic(stages, optimized)
            for table, expected in payload.items():
                assert storage.generation_vectors(store.conn, table) == dict(expected)
            if optimized and scenario == 'unchanged':
                assert stages['vector_changes'] == {}
            if optimized and scenario == 'partial':
                assert sum(delta['upserts'] for delta in stages['vector_changes'].values()) == 1
            results.append({'path': 'after_atomic' if optimized else 'before_atomic', 'stages': stages,
                            'serving_lock_holds': list(lock_probe.holds),
                            'serving_lock_max_ms': max((h['wall_s'] for h in lock_probe.holds), default=0) * 1000})

        # Isolate the cost of the newly added TEMP revision triggers. This is
        # strictly a diagnostic on the disposable connection, never a live fix.
        active_stages = {}
        storage.drop_snapshot_revision_triggers(store.conn)
        for _ in range(2):
            stages = active_stages = {}
            prior(stages)
            results.append({"path": "prior_writers_without_revision_tracking", "stages": stages})
        report = {"scenario": scenario, "vector_spaces": {name: {"rows": len(rows),
                                         "blob_mib": sum(len(blob) for _key, blob in rows) / 2**20}
                                     for name, rows in vectors.items()},
                  "modes": len(modes), "results": results}
        report_path = Path(f'/tmp/tuneconsole-publication-252-{scenario}.json')
        report_path.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps({"report": str(report_path), **report}), flush=True)
    finally:
        store.conn.close()


if __name__ == "__main__":
    faulthandler.dump_traceback_later(45, repeat=True)
    refresh = next((arg.split('=', 1)[1] for arg in sys.argv[2:] if arg.startswith('--refresh=')), None)
    projection = next((arg.split('=', 1)[1] for arg in sys.argv[2:] if arg.startswith('--projection=')), None)
    # The managed library runs the source tree without an installed distribution.
    with patch('yt_playlist.composition.updatecheck._raw_version', return_value='0.0.0.dev0'):
        print(json.dumps(measure(sys.argv[1], full_generation="--full-generation" in sys.argv[2:],
                                 refresh=refresh, projection=projection,
                                 inline_checkpoint='--inline-checkpoint' in sys.argv[2:])))
