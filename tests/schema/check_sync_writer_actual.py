"""Measure writer occupancy and queued playback work on a private library."""
from contextlib import closing
from copy import deepcopy
from threading import local as thread_state
from time import perf_counter
from types import SimpleNamespace

from tests.library_image.fixtures import managed_database
from tests.schema.check_radio_tuning_actual import _actual_controller, _prepared
from yt_playlist.composition.store import Store
from yt_playlist.core import worker_coordinator as workers
from yt_playlist.library import local_music


def test_sync_and_scan_writer(monkeypatch):
    report = {}
    path = managed_database(report=report)
    assert path
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = report['managed_library']['created_at']
        coordinator = workers.WorkerCoordinator(store)
        invoke = workers._invoke_finalizer
        holds, waits, urgent = [], [], []
        state = thread_state()

        def observe(target, *args, **kwargs):
            if getattr(state, 'writing', False):
                return invoke(target, *args, **kwargs)
            state.writing = True
            start = perf_counter()

            def playback():
                waits.append(perf_counter() - start)
                store.history.publish_listen_progress(now, now)

            if not urgent or urgent[-1].done():
                urgent.append(coordinator.submit(playback, priority=workers.URGENT))
            try:
                return invoke(target, *args, **kwargs)
            finally:
                state.writing = False
                holds.append((perf_counter() - start, target.__name__))

        def measure(name, work):
            holds.clear()
            waits.clear()
            urgent.clear()
            start = perf_counter()
            result = coordinator.submit(work).result(180)
            for pending in urgent:
                pending.result(20)
            print(name, 'seconds', round(perf_counter() - start, 3), 'turns', len(holds),
                  'longest', max(holds, default=None), 'playback wait', max(waits, default=0), flush=True)
            return result

        items = [dict(row, library=False, created_at=now) for row in store.conn.execute(
            """SELECT video_id,title,artist,duration_s,album,album_browse_id,artist_browse_id,thumbnail
               FROM catalog_tracks WHERE video_id IS NOT NULL AND title<>'' AND artist<>''
               ORDER BY id LIMIT 50""")]
        assert len(items) == 50
        monkeypatch.setattr(local_music, '_folder_available', lambda *args: True)
        local = local_music.LocalMusic(store, SimpleNamespace(accepting=False), lambda: False, now=lambda: now)
        monkeypatch.setattr(local, '_schedule_retry', lambda: None)
        monkeypatch.setattr(workers, '_invoke_finalizer', observe)
        try:
            entries = measure('import', lambda: store.tracks.upsert_tracks_batch(items))
            assert measure('repeat', lambda: store.tracks.upsert_tracks_batch(items)) == entries
            changed = [dict(item, duration_s=(item['duration_s'] or 0) + 1) for item in items]
            assert measure('changed', lambda: store.tracks.upsert_tracks_batch(changed)) == entries
            assert sum(name == '_publish_track' for _, name in holds) == len(items)
            snapshot = deepcopy(local.snapshot)
            print('local files', len(snapshot['files']), flush=True)
            measure('scan', lambda: local._finish_scan(snapshot, '', None, {}, finish_scan=True))
            assert not local.last_failure
            if snapshot['files']:
                identity, row = next(iter(local.snapshot['files'].items()))
                measure('identification', lambda: local._apply_identification(
                    {identity: (row, {})}, local._identity_epoch))
                assert local.snapshot['files'][identity]['review_token'] != row.get('review_token')
        finally:
            coordinator.shutdown()
            assert coordinator.join(30)
            monkeypatch.setattr(workers, '_invoke_finalizer', invoke)
        _measure_refill(monkeypatch, store, now)


def _measure_refill(monkeypatch, store, now):
    monkeypatch.setattr('yt_playlist.composition.updatecheck._raw_version', lambda: '0.dev0')
    seed = store.conn.execute("""SELECT identity_key FROM catalog_tracks
        WHERE lower(artist)='inxs' AND lower(title)='need you tonight'
        ORDER BY album='Kick' DESC LIMIT 1""").fetchone()[0]
    with _actual_controller(monkeypatch, store, now) as controller:
        assert controller.start(recording_key=seed)['ok']
        _prepared(controller)
        session = controller.session
        size = len(session.tracks)
        invoke = workers._invoke_finalizer
        holds = []

        def observe(target, *args, **kwargs):
            start = perf_counter()
            try:
                return invoke(target, *args, **kwargs)
            finally:
                holds.append((perf_counter() - start, target.__name__))

        with monkeypatch.context() as timing:
            timing.setattr(workers, '_invoke_finalizer', observe)
            assert controller._fill_recording_forward(session, size - 1)
            controller._persist(session)
        appends = [duration for duration, name in holds if name == '_append_prepared']
        assert len(appends) == len(session.tracks) - size
        print('radio refill', len(session.tracks) - size,
              'checkpoint', [duration for duration, name in holds if name == 'save'],
              'appends', appends, flush=True)
