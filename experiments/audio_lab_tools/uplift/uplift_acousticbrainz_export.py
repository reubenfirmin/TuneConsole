"""Refit only the AcousticBrainz Uplift output after changing its audio target."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import shutil

import numpy as np

from yt_playlist.core.numerics import single_threaded
from yt_playlist.controllers.vibe_prediction import configured
from yt_playlist.rec import acousticbrainz_vibes
from ..support.external_experiment import digest, save
from ..training import external_training as ridge


def export(dataset, directory, *, install=False):
    if directory.exists():
        raise ValueError('Choose a new export directory to preserve previous evidence')
    data = json.loads(dataset.read_text())
    examples, previous = data['examples'], data['previous_mapping']
    directory.mkdir(parents=True)
    save(directory / 'plan.json', {'dataset_sha256': digest(dataset),
        'target': 'PMEmo valence with the existing ordered excerpt rule',
        'evaluation': 'Five artist-separated outer folds; three inner folds choose ridge penalty by MAE.',
        'preserve': 'All five unrelated coefficient rows and their input normalization.',
        'limits': 'Specialist-target approximation, not an independent listening-purpose evaluation.'})
    shutil.copyfile(__file__, directory / 'export.py')
    x = np.array([row['inputs'] for row in examples])
    y = np.array([[row['target']] for row in examples])
    groups = np.array(ridge.validation_groups([
        {'id': str(row['recording']), 'group': row['recording'],
         'artist': '+'.join(f'credit {artist}' for artist in row['artists'])} for row in examples]))
    split = ridge.folds(groups)
    held = np.empty_like(y)
    for fold in range(5):
        train, test = split != fold, split == fold
        alpha = ridge.choose_alpha(x[train], y[train], groups[train], [0])
        model, = ridge.fit_path(x[train], y[train], [alpha])
        held[test] = ridge.predict(model, x[test])
    alpha = ridge.choose_alpha(x, y, groups, [0])
    fitted, = ridge.fit_path(x, y, [alpha])
    # Express the newly fitted row in the existing input normalization. Leaving
    # that shared normalization intact preserves the other five outputs exactly.
    weights = fitted['weights'][:, 0]
    intercept = fitted['intercept'][0] + np.sum(weights *
        (np.array(previous['mean']) - fitted['mean']) / fitted['scale'])
    converted = weights * np.array(previous['scale']) / fitted['scale']
    artifact = deepcopy(previous)
    artifact.pop('identity', None)
    artifact['coefficients']['uplift'] = [float(intercept), *converted.tolist()]
    artifact['alphas']['uplift'] = alpha
    artifact['specialists'] = {vibe: {'mode': mode, 'sha256': specialist['sha256']}
                               for vibe, mode, specialist, _ in configured().capture().specialists}
    artifact['target_updates'] = {'uplift': {'dataset_sha256': digest(dataset),
        'training_recordings': len(examples), 'alpha': alpha}}
    normalized = (x - artifact['mean']) / artifact['scale']
    actual = np.clip(intercept + normalized @ converted, 0, 1)
    expected = ridge.predict(fitted, x)[:, 0]
    assert np.max(np.abs(actual - expected)) < 1e-12
    assert all(artifact['coefficients'][vibe] == previous['coefficients'][vibe]
               for vibe in acousticbrainz_vibes.VIBES if vibe != 'uplift')
    path = directory / 'acousticbrainz-vibes.json'
    save(path, artifact)
    report = {'paired_recordings': len(examples), 'artist_groups': len(set(groups)),
        'held_out_mae': float(np.abs(held - y).mean()), 'alpha': alpha,
        'conversion_maximum_error': float(np.max(np.abs(actual - expected))),
        'artifact_sha256': digest(path), 'unchanged_outputs': [v for v in acousticbrainz_vibes.VIBES if v != 'uplift']}
    save(directory / 'report.json', report)
    if install:
        shutil.copyfile(path, acousticbrainz_vibes.ARTIFACT)
    print(json.dumps(report), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', required=True, type=Path)
    parser.add_argument('--directory', required=True, type=Path)
    parser.add_argument('--install', action='store_true')
    args = parser.parse_args()
    with single_threaded():
        export(args.dataset, args.directory, install=args.install)


if __name__ == '__main__':
    main()
