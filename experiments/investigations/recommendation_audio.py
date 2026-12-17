"""Matched local excerpts for the recording-neighbor comparison."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import time

import numpy as np

from experiments.audio_lab_tools.audio import encoder_assets as assets
from experiments.audio_lab_tools.audio.quality_reference_audio import Extractor, provenance, response
from experiments.audio_lab_tools.support.external_experiment import digest, pcm, probe
from yt_playlist.repos.recording_library import ENRICHMENT_SQL


WORKER = Path(assets.__file__).with_name('mert_worker.py')


def tracks(database):
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        rows = db.execute(f'''SELECT e.recording_id, e.identity_key, s.local_path,
            e.in_library, e.in_discovery, r.effective_artist, r.effective_title, r.genre_key, m.group_id
            FROM ({ENRICHMENT_SQL}) e JOIN track_sources s USING(recording_id)
            JOIN recordings r ON r.id=e.recording_id LEFT JOIN group_members m USING(recording_id)
            WHERE s.source_type='local' AND s.local_present=1
            ORDER BY e.recording_id, s.playback_preferred DESC, s.id''')
        seen = set()
        for rid, key, path, library, discovery, artist, title, genre, group in rows:
            if rid not in seen and Path(path).is_file():
                seen.add(rid)
                yield dict(id=rid, key=key, audio=path, library=library, discovery=discovery,
                           artist=artist, title=title, genre=genre, group=group)


def extract(rows, directory):
    env = dict(os.environ, HF_HOME=str(assets.ROOT/'hf-cache'), HF_HUB_OFFLINE='1',
               TRANSFORMERS_OFFLINE='1', TOKENIZERS_PARALLELISM='false', OMP_NUM_THREADS='1')
    with TemporaryDirectory(prefix='neighbor-') as scratch, Extractor(Path(scratch)) as cnn:
        tmp = Path(scratch)
        (tmp/'chunks').mkdir(exist_ok=True)
        env['HF_MODULES_CACHE'] = str(tmp/'modules')
        worker = subprocess.Popen([assets.PYTHON, '-B', WORKER, assets.MODEL], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True, env=env)
        try:
            runtime = response(worker, 'READY ')
            for row in rows:
                path = directory / f"{row['id']}.npz"
                if path.exists():
                    with np.load(path) as prior:
                        if str(prior['sha']) != row['audio_sha256']:
                            raise ValueError('Changed audio')
                    continue
                duration, _ = probe(row['audio'])
                if duration < 10:
                    print('Too short', row['id'], flush=True)
                    continue
                starts = [(duration - 10) * fraction for fraction in (.2, .5, .8)]
                musicnn, mert, costs = [], [], []
                for start in starts:
                    before = time.monotonic()
                    vector, _ = cnn.chunk(row, start)
                    middle = time.monotonic()
                    pcm(row['audio'], start, 24000, 1, tmp/'excerpt.f32')
                    worker.stdin.write(json.dumps(dict(id=row['id'], pcm=str(tmp/'excerpt.f32'))) + '\n')
                    worker.stdin.flush()
                    result = response(worker, 'RESULT ')
                    if result['id'] != row['id'] or result['frames'] != 749:
                        raise ValueError('Mismatched MERT interval')
                    musicnn.append(vector)
                    mert.append(result['embedding'])
                    costs.append([middle-before, time.monotonic()-middle, result['peak_rss_bytes']])
                np.savez(tmp/'vectors.npz', sha=row['audio_sha256'], starts=starts, costs=costs,
                         musicnn=np.asarray(musicnn, 'f4'), mert=np.asarray(mert, 'f4'),
                         runtime=json.dumps(runtime))
                staging = path.with_suffix('.partial')
                staging.write_bytes((tmp/'vectors.npz').read_bytes())
                staging.replace(path)
                print('Extracted', row['id'], flush=True)
        finally:
            worker.terminate()
            worker.wait(timeout=15)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('directory', type=Path)
    parser.add_argument('--workers', type=int, choices=range(1, 5), default=3)
    args = parser.parse_args()
    args.directory.mkdir(parents=True, exist_ok=True)
    model = json.loads((assets.ROOT/'assets.json').read_text())
    for item in model['files']:
        if digest(assets.MODEL/item['name']) != item['sha256']:
            raise ValueError('Changed checkpoint')
    rows = list(tracks(args.database))
    for row in rows:
        row['audio_sha256'] = digest(row['audio'])
    plan = args.directory/'plan.json'
    spec = dict(rows=rows, musicnn=provenance(), mert=model, worker=digest(WORKER),
                script=digest(__file__), workers=args.workers)
    if plan.exists() and json.loads(plan.read_text()) != spec:
        raise ValueError('Use a new directory for changed inputs')
    plan.write_text(json.dumps(spec, sort_keys=True))
    print('Matched recordings', len(rows), flush=True)
    with ThreadPoolExecutor(args.workers) as pool:
        tasks = [pool.submit(extract, rows[i::args.workers], args.directory) for i in range(args.workers)]
        for task in tasks:
            task.result()


if __name__ == '__main__':
    main()
