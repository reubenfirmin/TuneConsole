"""Cluster heat needs neighboring relationships, not a single large score."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_heat_distinguishes_dense_supported_blocks_from_isolated_pairs():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required for heatmap checks')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const context = vm.createContext({});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/taste-liked-heatmap.js', 'utf8'), context);
vm.runInContext(`
const count = 44, weights = new Float64Array(count * count);
const pair = (a, b, value) => { weights[a * count + b] = weights[b * count + a] = value; };
for (let a = 0; a < 8; a++) for (let b = a + 1; b < 8; b++) pair(a, b, .72);
for (let a = 12; a < 20; a++) for (let b = a + 1; b < 20; b++) pair(a, b, .054);
for (let a = 24; a < 32; a++) for (let b = a + 1; b < 32; b++) pair(a, b, .0072);
pair(0, 7, 0); // An unmeasured hole inside the dense block must remain unheated.
pair(40, 41, .72); // Identical individual strength, without a surrounding cluster.
const heat = tasteLikedClusterHeat(weights, count);
if (!(heat[3 * count + 4] > .9)) throw Error('Dense supported block is not hot');
if (!(heat[15 * count + 16] > .25)) throw Error('Moderate supported density received no visible heat');
if (heat[40 * count + 41] > 1e-10) throw Error('Isolated pair created its own hotspot');
if (heat[27 * count + 28] > 1e-10) throw Error('Thin evidence rivaled the strongly supported block');
if (heat[7] !== 0) throw Error('Heat invented a missing relationship');
for (let a = 0; a < count; a++) for (let b = 0; b < count; b++) {
  if (!Number.isFinite(heat[a * count + b])) throw Error('Non-finite heat');
  if (Math.abs(heat[a * count + b] - heat[b * count + a]) > 1e-10) throw Error('Asymmetric heat');
}
// Self-resemblance, even very large, cannot supply evidence for a cluster.
for (let a = 0; a < count; a++) weights[a * count + a] = 1000;
const withDiagonal = tasteLikedClusterHeat(weights, count);
if (heat.some((value, index) => value !== withDiagonal[index])) throw Error('Diagonal changed heat');
for (const size of [0, 1, 2, 32]) {
  const isolated = new Float64Array(size * size);
  if (size > 1) isolated[1] = isolated[size] = 1;
  if (tasteLikedClusterHeat(isolated, size).some(value => value > 1e-10))
    throw Error('A pair and its mirrored copy created a cluster');
}
`, context);
"""
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
