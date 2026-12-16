"""Opt-in fresh-process maintenance/logging probe on an isolated fixture library.

./experiments/run.py investigate bench_maintenance_logging.py -s
This focused investigation does not acquire the global-suite lock.
No live library, provider requests or playback are involved.
"""
from collections import Counter
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

from yt_playlist.core.numerics import limit_native_threads
from yt_playlist.composition.store import Store
from yt_playlist.core.work_diagnostics import work_span
from yt_playlist.composition import model_composition, pool_composition
from yt_playlist.core.activity import WorkBudgetExceeded
from yt_playlist.rec import home_prepared


def measure(directory):
    limit_native_threads()
    store = Store(directory / 'library.db')
    store.init_schema()
    identity = store.accounts.upsert_account('Logging probe', None, True)
    tracks = []
    # Mode discovery requires at least 80 content vectors. Include enough real
    # library members to exercise populated bundles rather than the cold path.
    for i in range(96):
        tid = store.tracks.upsert_track(f'probe-{i}', f'Song {i}', f'Artist {i // 4}', None, None)
        store.tracks.set_track_genre(tid, ('Techno', 'Jazz', 'Rock')[i // 32])
        tracks.append(tid)
    for i in range(12):
        pid = store.playlists.upsert_playlist(identity, f'playlist-{i}', f'Playlist {i}', 16, '', 1)
        store.playlists.set_playlist_tracks(pid, (tracks + tracks)[i * 8:i * 8 + 16])
    store.settings.set_setting('rec_dim', '16')
    store.rec_proposals.put_proposals(home_prepared.REVISIT_SURFACE,
                                      {'rediscover': [{'id': 1, 'name': 'Last good playlist'}]}, time.time())
    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    log = logging.getLogger('yt_playlist')
    previous_level = log.level
    log.setLevel(logging.DEBUG)
    handler = Capture()
    log.addHandler(handler)
    started = time.monotonic()
    start_utc = datetime.now(timezone.utc).isoformat()
    store.maintenance_diagnostics.started = started
    fits = bundles = guarded = budget = 0
    try:
        attempt = 0
        while time.monotonic() - started < 61:
            now = time.time()
            store.tracks.set_track_year(tracks[0], str(1980 + attempt))
            with work_span('rec: recommendation models', announce=True, level=logging.DEBUG):
                prepared = model_composition.preparation(store).rebuild(now)
                assert prepared is not None and 'rec_content_vectors' in prepared['vectors']
                fits += 1
            with work_span('rec: recording rankings', announce=True, level=logging.DEBUG):
                pool_composition.scheduled(store, now)
                assert store.recommendations.available('home')
                bundles += 1
                with store.read_snapshot() as snapshot:
                    dimension = snapshot.store.settings.get_setting('rec_dim')
                    store.settings.set_setting('rec_dim', '17' if dimension == '16' else '16')
                    assert not snapshot.publish(lambda: None, validate_inputs=True)
                    guarded += 1
            with work_span('rec: Home collections', announce=True, level=logging.DEBUG):
                # Expire the first component inside the Home budget handler.
                with patch.object(home_prepared.surfaces, 'rediscover_playlists',
                                  side_effect=WorkBudgetExceeded('budget exhausted')):
                    assert home_prepared.prepare_revisit(store, now) is False
                budget += 1
            store.maintenance_diagnostics.flush()
            attempt += 1
            time.sleep(max(0, min(started + 61, started + attempt * 2) - time.monotonic()))
        store.maintenance_diagnostics.flush()
        elapsed = time.monotonic() - started
        info = [r for r in records if r.levelno >= logging.INFO]
        summaries = [r for r in info if r.msg.startswith('Maintenance summary:')]
        (directory / 'maintenance-debug.log').write_text('\n'.join(
            f'{datetime.fromtimestamp(r.created, timezone.utc).isoformat()} '
            f'{r.levelname} {r.name} {r.getMessage()}' for r in records) + '\n')
        (directory / 'maintenance-info.log').write_text('\n'.join(
            f'{datetime.fromtimestamp(r.created, timezone.utc).isoformat()} '
            f'{r.levelname} {r.name} {r.getMessage()}' for r in info) + '\n')
        pools = [store.recommendations.page('home', 'all', purpose)
                 for purpose in ('wheelhouse', 'explore', 'comfort', 'fresh')]
        bundled_tracks = {item['key'] for pool in pools for item in pool}
        return {'start_utc': start_utc, 'end_utc': datetime.now(timezone.utc).isoformat(),
                'elapsed_s': elapsed, 'levels': dict(Counter(r.levelname for r in records)),
                'summary_count': len(summaries), 'summaries': [r.getMessage() for r in summaries],
                'other_messages': [r.getMessage() for r in info if r not in summaries],
                'model_publications': fits, 'bundle_publications': bundles,
                'source_deferrals': guarded, 'home_budget_deferrals': budget,
                'modeled_tracks': store.rec_model.rec_vectors_count(),
                'prepared_pools': sum(bool(pool) for pool in pools),
                'prepared_bundle_tracks': len(bundled_tracks),
                'last_good_home': store.rec_proposals.get_proposals(home_prepared.REVISIT_SURFACE)}
    finally:
        log.removeHandler(handler)
        log.setLevel(previous_level)
        store.conn.close()


def test_fresh_process_live_log_window(tmp_path):
    child = subprocess.run([sys.executable, str(Path(__file__).resolve()), str(tmp_path)],
                           capture_output=True, text=True, timeout=90)
    assert child.returncode == 0, child.stderr
    result = json.loads(child.stdout)
    report = Path(os.environ.get('TUNECONSOLE_LOG_REPORT', str(tmp_path / 'maintenance.json')))
    report.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({'report': str(report), 'logs': str(tmp_path), **result}), flush=True)
    assert result['elapsed_s'] >= 61
    assert result['summary_count'] == 1
    assert result['levels'].get('INFO') == 1, result['other_messages']
    assert result['model_publications'] >= 20
    assert result['bundle_publications'] == result['model_publications']
    assert result['source_deferrals'] == result['home_budget_deferrals'] == result['bundle_publications']
    assert result['modeled_tracks'] == 96
    assert result['prepared_pools'] > 0
    assert result['prepared_bundle_tracks'] > 0
    assert result['last_good_home'] == {'rediscover': [{'id': 1, 'name': 'Last good playlist'}]}


if __name__ == '__main__':
    print(json.dumps(measure(Path(sys.argv[1]))))
