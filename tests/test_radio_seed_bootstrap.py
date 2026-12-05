"""Radio's visible seed rows must belong to their recorded offer."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_bootstrap_never_pairs_cached_seed_rows_with_a_different_offer():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required to exercise the Radio bootstrap')
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const cache = {seeds: [{key: 'old', video_id: 'old-video'}], seedMenu: 'old-menu'};
const context = vm.createContext({
  URL, console, location: new URL('http://localhost/#radio'),
  sessionStorage: {getItem: key => key === 'radio-view' ? JSON.stringify(cache) : null},
});
for (const file of ['radio-artwork.js', 'radio.js'])
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/' + file, 'utf8'), context);
const bootstrap = value => vm.runInContext(`radioHome(${JSON.stringify(value)})`, context);

let radio = bootstrap({state: {active: false}, seeds: [], seedMenu: 'new-menu'});
assert.equal(radio.seeds.length, 0, 'a new empty offer cannot inherit old visible rows');
assert.equal(radio.seedMenu, null, 'no rows means no visible menu to capture');
assert.equal(radio.loaded, false, 'Radio can request fresh eligible seeds');

radio = bootstrap({state: {active: false}, seeds: [], seedMenu: 'old-menu'});
assert.equal(radio.seeds.length, 0, 'filtered-out rows cannot reappear from cache');
assert.equal(radio.seedMenu, null);

radio = bootstrap({state: {active: false}, seeds: [{key: 'new', video_id: 'new-video'}],
  seedMenu: 'new-menu'});
assert.deepEqual(Array.from(radio.seeds, row => row.video_id), ['new-video']);
assert.equal(radio.seedMenu, 'new-menu');
assert.equal(radio.loaded, true);

radio = bootstrap({state: {active: false, used_seed_menu: 'new-menu'},
  seeds: [{key: 'new', video_id: 'new-video'}], seedMenu: 'new-menu'});
assert.equal(radio.seeds.length, 0, 'a consumed offer cannot be exposed again');
assert.equal(radio.seedMenu, null);
"""
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
