"""Radio landscapes start with distinct folds and resume their saved motion."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_artwork_session_identity_randomness_and_persistence():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise radio artwork")
    script = r"""
const assert = require('node:assert/strict');
// Keep full precision, but never ask Node to diff tens of thousands of
// coordinates on failure. Its line diff can exhaust the host's memory.
const sameDrawing = require('node:util').isDeepStrictEqual;
const fs = require('node:fs');
const vm = require('node:vm');
const storage = new Map([['radio-artwork-phase', '15']]);
const math = Object.create(Math);
let random = .1;
math.random = () => random;
const context = vm.createContext({Math: math,
  cancelAnimationFrame() {},
  sessionStorage: {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key),
  },
});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/radio-artwork.js', 'utf8'), context);
const model = playlistId => Object.assign(vm.runInContext('radioArtwork()', context), {
  artworkView: {playlistId, connectedSlot: 0, directionCount: 4},
  drawingSpace: {width: 1200, historyHeight: 340, gapHeight: 112},
  queueCenters: {},
});
const paths = radio => Array.from({length: 14}, (_, i) => radio.waveLine(i));
const first = model('one');
first.syncArtworkSession();
assert.equal(first.artworkPhase, 0, 'legacy global progress cannot scramble a new session');
const composed = paths(first);
first.artworkPhase = Math.PI * 5;
const evolved = paths(first), seed = first.artworkSeed;
assert(!sameDrawing(evolved, composed), 'the drawing evolves over time');
first.pauseArtworkMotion();
const resumed = model('one');
resumed.syncArtworkSession();
assert.equal(resumed.artworkPhase, first.artworkPhase);
assert.equal(resumed.artworkSeed, seed);
assert(sameDrawing(paths(resumed), evolved), 'navigation restores the same geometry and rhythms');
resumed.syncArtworkSession();
assert(sameDrawing(paths(resumed), evolved), 'status refreshes do not choose another motion');

random = .8;
first.artworkView.playlistId = 'two';
first.syncArtworkSession();
assert.equal(first.artworkPhase, 0);
assert.notEqual(first.artworkSeed, seed);
const second = paths(first);
assert(!sameDrawing(second, composed), 'the first frame already has a new layout');
first.artworkPhase = resumed.artworkPhase;
assert(!sameDrawing(paths(first), evolved), 'sessions reach different shapes after equal listening time');
const before = paths(first);
first.artworkPhase += .00001;
const after = paths(first);
assert.ok(before.every(({points}, j) => points.every((value, i) => Math.abs(value - after[j].points[i]) < .1)),
  'randomness changes the trajectory without frame-to-frame jumps');

first.artworkView.playlistId = null;
first.syncArtworkSession();
assert.equal(first.artworkPhase, 0);
assert.equal(storage.has('radio-artwork'), false, 'ending a session clears its saved drawing');
first.artworkView.playlistId = 'two';
first.syncArtworkSession();
assert.equal(first.artworkPhase, 0);

for (const saved of ['null', '{bad', JSON.stringify({playlistId: 'bad', phase: -1, seed: 1}),
  JSON.stringify({playlistId: 'bad', phase: 2, seed: 'invalid'}),
  JSON.stringify({playlistId: 'another', phase: 12, seed: 1})]) {
  storage.set('radio-artwork', saved);
  const fresh = model('bad');
  fresh.syncArtworkSession();
  assert.equal(fresh.artworkPhase, 0);
  assert(sameDrawing(paths(fresh), second), 'invalid storage starts a new drawing');
}
context.sessionStorage.getItem = () => { throw new Error('storage unavailable'); };
context.sessionStorage.setItem = context.sessionStorage.getItem;
context.sessionStorage.removeItem = context.sessionStorage.getItem;
const privateSession = model('private');
privateSession.syncArtworkSession();
privateSession.pauseArtworkMotion();
assert(sameDrawing(paths(privateSession), second), 'blocked storage still gives a seeded drawing');
"""
    result = subprocess.run([node, "-e", script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr


def test_wave_shapes_use_only_the_current_five_seconds_and_glide_between_slices():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required to exercise radio artwork')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const sameDrawing = require('node:util').isDeepStrictEqual;
const source = fs.readFileSync('src/yt_playlist/web/static/radio-artwork.js', 'utf8');
function draw(packets, seed = 15) {
  const window = new EventTarget(), document = new EventTarget();
  let frame, now = 0;
  const context = vm.createContext({window, document, performance: {now: () => now},
    requestAnimationFrame(callback) { frame = callback; return 1; }, cancelAnimationFrame() {frame = null;},
    sessionStorage: {getItem: () => JSON.stringify({seed, playlistId:'air', phase:0}), setItem() {}}});
  vm.runInContext(source, context);
  const model = vm.runInContext('radioArtwork()', context);
  model.artworkView = {playlistId: 'air', recordingId: 1, moving: true, connectedSlot: 0};
  model.initArtwork();
  model.syncArtworkMotion();
  const shape = () => Array.from({length: 14}, (_, i) => structuredClone(model.waveLine(i)));
  const before = shape();
  for (const packet of packets)
    window.dispatchEvent(Object.assign(new Event('playback-levels'), {detail: [packet]}));
  assert(sameDrawing(shape(), before), 'receiving a packet cannot jump the drawing');
  frame(now += 16);
  const first = shape();
  model.artworkView.moving = false;
  frame(now += 5000);
  assert(sameDrawing(shape(), first), 'paused artwork stays still');
  model.artworkView.moving = true;
  model.syncArtworkMotion();
  for (let i = 0; i < 750; i++) frame(now += 20);
  const opening = structuredClone(model.waveLine(7));
  frame(now += 500);
  const step = diff(coords(model.waveLine(7)), coords(opening));
  assert.ok(step > 0 && step < .5, 'a delayed frame cannot jump through the opening');
  for (let i = 0; i < 2250; i++) frame(now += 20);
  const result = {first, opening, paths: shape(), ink: structuredClone(model.waveInk)};
  window.dispatchEvent(Object.assign(new Event('playback-levels'), {detail: [packet(11, [229])]}));
  assert(sameDrawing(shape(), result.paths), 'a new seed waits for the frame');
  frame(now += 16);
  const moved = coords(model.waveLine(7)), previous = coords(result.paths[7]);
  assert.ok(diff(moved, previous) > 0 && diff(moved, previous) < .1, 'move slightly on the very next frame');
  for (let i = 1; i < 31; i++) frame(now += 16);
  assert.ok(diff(coords(model.waveLine(7)), previous) < 2, 'the pen coasts between half-second packets');
  const slowStart = shape();
  for (let i = 0; i < 15; i++) frame(now += 1000 / 15);
  // A fern leaflet may barely move while the rest of the frond turns.
  const travel = Math.max(...shape().map((path,i) => diff(coords(path), coords(slowStart[i]))));
  assert.ok(travel > 1 && travel < 12, 'a slow renderer should still show motion over one second');
  model.destroyArtwork();
  return result;
}
const packet = (start, values, play = 'first', id = 1) => ({recording_id: id, play_id: play,
  levels: values.map((v, i) => [start + i, v, v + 15])});
const coords = path => path.points;
const diff = (a, b) => Math.max(...a.map((v, i) => Math.abs(v - b[i])));
const rise = [65, 80, 100, 137, 140, 155, 167, 191, 199, 215];
const swell = draw([packet(1, rise)]);
const z = swell.paths[7].depth;
assert.ok(Math.max(...z) < 0 && Math.max(...z) - Math.min(...z) > 20,
  'the ribbon bends through space behind the disc');
assert(!sameDrawing(z, swell.paths[8].depth));
assert(!sameDrawing(swell.paths, draw([packet(1, rise)], 980).paths),
  'different sessions retain different layouts even during identical audio');
assert(sameDrawing(swell, draw([packet(0, [225]), packet(1, rise)])), 'the eleventh sample expires');
assert(sameDrawing(swell, draw([packet(1, rise), packet(11, [95], 'other', 2)])), 'ignore another recording');
assert(sameDrawing(draw([packet(2, [100])]), draw([packet(1, [230]), packet(2, [100], 'replay')])),
  'a replay clears earlier levels');
assert(sameDrawing(draw([packet(20, [100])]), draw([packet(1, [230]), packet(20, [100])])),
  'a gap clears earlier levels');
const fall = draw([packet(1, rise.slice().reverse())]);
assert(!sameDrawing(swell.paths, fall.paths));
assert(!sameDrawing(swell.ink, fall.ink));
assert(!sameDrawing(swell.ink.warp, fall.ink.warp), 'the label follows the order of the audio samples');
for (let i=0;i<2;i++) {
  const beam = swell.ink.beams[i];
  assert(beam.every(Number.isFinite));
  assert(beam[2]>0 && beam[2]<1 && beam[3]>0);
  assert(!sameDrawing(beam,fall.ink.beams[i]), 'the audio sequence steers each corner light');
}
const close = packet(1, rise);
close.levels[4][2] += 1;
assert.ok(diff(coords(draw([close]).paths[7]), coords(swell.paths[7])) > 40,
  'a single peak byte can change the whole figure');
const early = diff(coords(swell.first[7]), coords(fall.first[7]));
const opening = diff(coords(swell.opening), coords(fall.opening));
const later = diff(coords(swell.paths[7]), coords(fall.paths[7]));
assert.ok(early < 1 && opening > 1 && opening < later / 2 && later > 20, {early, opening, later});
"""
    subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1], check=True, timeout=10)


def test_track_changes_morph_from_current_contours_and_skip_repeated_shapes():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required to exercise radio artwork')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
let stored, draws = 0;
const math = Object.create(Math);
math.random = () => { draws++; return 0; };
const context = vm.createContext({Math: math, sessionStorage: {
  getItem() {return stored}, setItem(key, value) {stored = value},
}});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/radio-artwork.js', 'utf8'), context);
const radio = vm.runInContext('radioArtwork()', context);
radio.artworkView = {playlistId: 'live', recordingId: 1};
const select = id => {
  radio.artworkView.recordingId = id;
  radio.syncArtworkSession();
  radio.pauseArtworkMotion();
  const saved = JSON.parse(stored);
  return saved.figureSeed % saved.families;
};
const line = () => radio.waveLine(5).points;
const distance = (a,b) => Math.max(...a.map((v,i) => Math.abs(v-b[i])));
const advance = seconds => { radio.artworkPhase += seconds * Math.PI * 2 / 720; };
const circle = (path, width, height) => {
  const radii = [];
  for (let i = 0; i < path.length; i += 2)
    radii.push(Math.hypot(path[i]-width/2, path[i+1]-height/2));
  assert(Math.max(...radii)-Math.min(...radii) < .001, 'one circular ring across the stage');
  return radii[0];
};
radio.waveBounds = {width: 1200, height: 750};
assert.equal(select(1), 0);
const inner = circle(radio.waveLine(0).points, 1200, 750);
assert(circle(radio.waveLine(13).points, 1200, 750) > inner + 200);
radio.waveBounds = {width: 1200, height: 625};
circle(radio.waveLine(0).points, 1200, 625);
advance(1);
const first = line(), initialDraws = draws;
select(1);
assert.equal(draws, initialDraws, 'a status event must not reroll the track');
assert.equal(select(2), 1, 'even the same random number picks a different family');
assert.equal(distance(first,line()), 0);
let middle = first;
for (let second = 0; second < 12; second++) {
  advance(1);
  const next = line();
  for (let k = 0; k < next.length; k += 2)
    assert(Math.hypot(next[k]-middle[k], next[k+1]-middle[k+1]) < 4,
      'even distant points stay at drift speed through the track change');
  middle = next;
}
assert(distance(first,middle) > 10);
const resumed = vm.runInContext('radioArtwork()', context);
radio.pauseArtworkMotion();
resumed.waveBounds = radio.waveBounds;
resumed.artworkView = radio.artworkView;
resumed.syncArtworkSession();
assert(distance(resumed.waveLine(5).points,middle) < .001, 'resume mid-journey');
assert.equal(select(3), 0);
assert(distance(middle,line()) < .001, 'a rapid skip starts at the blended shape');
advance(1200);
const arrived = line();
circle(arrived, 1200, 625);
advance(1);
const evolving = line();
assert(distance(arrived,evolving) > .01 && distance(arrived,evolving) < 4,
  'each point resumes evolving from the seed outline at the same pace');
for(let i=0;i<80;i++) { advance(1); line(); }
const bent = line();
const radii = Array.from({length:512}, (_,k) => Math.hypot(bent[2*k]-600,bent[2*k+1]-312.5));
assert(Math.max(...radii)-Math.min(...radii)>45, 'local arcs move independently after forming a circle');
radio.pauseArtworkMotion();
const restored = vm.runInContext('radioArtwork()', context);
restored.artworkView = radio.artworkView;
restored.waveBounds = radio.waveBounds;
restored.syncArtworkSession();
assert(distance(line(),restored.waveLine(5).points) < .001);

// Reproduce the long trip from the rosette to spokes. Check the actual
// positions over a track, including the recording stored on navigation.
math.random = () => 0;
assert.equal(select(4), 1);
const draw = () => { for (let i = 0; i < 14; i++) radio.waveLine(i); };
for (let t = 0; t < 180; t++) { advance(1); draw(); }
math.random = () => 1.3/20;
assert.equal(select(5), 2);
for (let t = 0; t < 180; t++) { advance(1); draw(); }
radio.pauseArtworkMotion();
const saved = JSON.parse(stored);
assert.equal(saved.figureTrack, 5);
for (const path of saved.positions) {
  const pending = path.filter((v,k) => k%4 === 3 && v);
  assert(pending.length < path.length/4 * .1, 'each loop should form the spokes during this track');
}
"""
    subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1], check=True, timeout=10)


def test_queued_artwork_travels_early_and_reaches_the_seed_at_thirty_percent():
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
let saved, position = 0, videoId = 'v1';
const math = Object.create(Math);
math.random = () => 0;
const context = vm.createContext({Math:math, window: {playbackStatus: {progress: () => ({position,videoId})}},
  sessionStorage: {getItem(key) {if (key==='radio-artwork') return saved}, setItem(key,v) {saved=v}}});
for (const name of ['radio-artwork','radio'])
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/'+name+'.js','utf8'),context);
const model = vm.runInContext('radioHome()',context);
const tracks = [365,335,401,15,387].map((duration,i)=>({
  recording_id:i+1, duration, video_id:'v'+(i+1)}));
model.state={playlist_id:'mix',episode_id:'one',active:true,position:0,tracks};
model.waveBounds={width:1600,height:960};
const draw=()=>{ for (let i=0;i<14;i++) model.waveLine(i); };
const advance=seconds=>{
  for(let t=0;t<seconds;t+=2){
    const step=Math.min(2,seconds-t);
    model.artworkPhase+=step*Math.PI/360;
    position+=step;
    draw();
  }
};
const snapshot=()=>{model.pauseArtworkMotion(); return JSON.parse(saved)};
for (const [i,roll] of [.99,.01,.25,.35].entries()) {
  math.random=()=>roll;
  model.syncArtworkSession();
  draw();
  advance(tracks[i].duration-position);
  const plan=snapshot().upcoming;
  assert.equal(plan.id,i+2);
  model.hoveredSlot=2;
  model.syncArtworkSession();
  const before=model.waveLine(5).points;
  model.state.position++;
  position=0;
  videoId=tracks[i+1].video_id;
  math.random=()=>[.01,.25,.35,0][i];
  model.syncArtworkSession();
  assert.deepEqual(before,model.waveLine(5).points,'committing the next recording cannot snap');
  advance(.3*tracks[i+1].duration);
  const arrived=snapshot();
  assert.equal(arrived.figureSeed,plan.seed,'preview and playback must preserve the planned shape');
  for(const path of arrived.positions)
    assert(!path.some((v,k)=>k%4===3 && v),'all points must have reached the seed by 30%');
}
model.playback={entry:{source:'local',recordingId:5,radio:{episode_id:'one'},duration:387},position:141,
  upNext:[{recordingId:9,duration:210}]};
assert.equal(model.artworkView.timeline.nextId,9);
assert.equal(model.artworkView.timeline.position,141);
context.window.playbackController={state:()=>({...model.playback,position:190})};
assert.equal(model.artworkView.timeline.position,190,'queue updates read the advancing local playhead');
"""
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required to exercise radio artwork')
    subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1], check=True, timeout=20)


def test_one_hundred_sessions_have_distinct_two_minute_landscapes():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise radio artwork")
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const math = Object.create(Math);
const context = vm.createContext({Math: math, cancelAnimationFrame() {}, sessionStorage: {
  getItem() { return null; }, setItem() {}, removeItem() {},
}});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/radio-artwork.js', 'utf8'), context);
const radio = vm.runInContext('radioArtwork()', context);
radio.artworkView = {connectedSlot: 0, directionCount: 4};
const coordinates = () => {
  let drawing;
  for (let i = 0; i < 14; i++) {
    const {points} = radio.waveLine(i);
    assert(points.every(Number.isFinite));
    drawing ??= new Float32Array(14 * points.length);
    drawing.set(points, i * points.length);
  }
  return drawing;
};
// At this viewport the ten-pixel bins fit into one byte per coordinate.
const signature = points => Buffer.from(points.map(v => Math.round(v / 10))).toString('latin1');
const shapes = [], signatures = new Set(), openings = new Set(), peakLocations = new Set();
const busiest = new Set();
for (let run = 0; run < 100; run++) {
  const seed = Math.imul(run + 1, 2654435761) >>> 0;
  math.random = () => seed / 4294967296;
  radio.artworkView.playlistId = `session-${run}`;
  radio.syncArtworkSession();
  const initial = coordinates();
  openings.add(signature(initial));
  const turns = [0, 0, 0, 0, 0];
  const lineLength = initial.length / 14;
  for (let i = 7 * lineLength + 2; i < 8 * lineLength - 2; i += 2) {
    if ((initial[i] - initial[i-2]) * (initial[i+2] - initial[i]) < 0)
      turns[Math.min(4, Math.max(0, Math.floor(initial[i] / 240)))]++;
  }
  busiest.add(turns.indexOf(Math.max(...turns)));
  radio.artworkPhase = 120000 * Math.PI * 2 / 720000;
  const evolved = coordinates();
  // Coarsen to ten pixels and exclude opacity: distinct colors or subpixel
  // jitter cannot satisfy the requirement for visibly different shapes.
  signatures.add(signature(evolved));
  shapes.push(evolved);
  let peak = 0;
  for (let i = 0; i < lineLength; i += 2) {
    if (initial[i] < 60 || initial[i] > 1140) continue;
    if (Math.hypot(evolved[i] - initial[i], evolved[i + 1] - initial[i + 1]) >
        Math.hypot(evolved[peak] - initial[peak], evolved[peak + 1] - initial[peak + 1])) peak = i;
  }
  peakLocations.add(Math.floor(initial[peak] / 120));
  radio.artworkPhase += .00001;
  const next = coordinates();
  assert(evolved.every((value, i) => Math.abs(value - next[i]) < .1),
    'Each seeded trajectory stays continuous between frames');
}
assert.equal(openings.size, 100, 'sessions must already differ on frame one');
assert.equal(busiest.size, 5, 'the densest folds can land anywhere across the canvas');
assert.equal(signatures.size, 100, '100 runs must have 100 visibly distinct results at two minutes');
assert(peakLocations.size >= 6, 'Large changes must appear across the drawing, not at fixed fold points');
const distances = [];
for (let i = 0; i < shapes.length; i++) for (let j = i + 1; j < shapes.length; j++) {
  let sum = 0;
  for (let point = 0; point < shapes[i].length; point += 2) {
    const dx = shapes[i][point] - shapes[j][point], dy = shapes[i][point+1] - shapes[j][point+1];
    sum += Math.sqrt(dx * dx + dy * dy);
  }
  distances.push(sum / (shapes[i].length / 2));
}
distances.sort((a, b) => a - b);
assert(distances[Math.floor(distances.length / 2)] > 40, 'Typical runs must differ by more than small jitter');
"""
    result = subprocess.run([node, "-e", script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr


def test_stream_helix_connects_the_card_center_to_the_track_list():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required to exercise radio artwork')
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm');
const context = vm.createContext({});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/radio-artwork.js', 'utf8'), context);
const model = vm.runInContext('radioArtwork()', context);
model.artworkView = {connectedSlot: 1, directionCount: 4};
for (const width of [960, 1200, 1440]) {
  model.waveBounds = {width: width+610, height: 1000};
  model.queueCenters = {0: 120, 1: 370, 2: 630, 3: 880};
  for (const gapHeight of [92,112,128]) {
    model.drawingSpace = {width, historyHeight: 340, gapHeight};
    model.junctionHub = {x: 510, y: 54};
    model.fieldHub = {x: 305+width*.51, y: 400+gapHeight*54/112, r: 32};
    for (let slot = 0; slot < 4; slot++) {
      model.artworkView.connectedSlot = slot;
      model.junctionX = model.queueCenters[slot];
      const helix = model.streamHelix();
      assert(Math.abs(helix.x - (305+width*model.queueCenters[slot]/1000)) < .001);
      assert.equal(helix.top, 400);
      assert.equal(helix.height, gapHeight);
      if (slot) assert(Math.abs(helix.activeX - (305+width*.12)) < .001);
      else assert.equal(helix.activeX, null);
    }
  }
}
"""
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr


def test_artwork_owns_motion_and_geometry_without_session_payloads():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise radio artwork")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const document = new EventTarget(), window = new EventTarget();
const frames = new Map(), storage = new Map();
let now = 0, frameId = 0;
document.hidden = false;
const context = vm.createContext({document, window, performance: {now: () => now},
  requestAnimationFrame: callback => { frames.set(++frameId, callback); return frameId; },
  cancelAnimationFrame: id => frames.delete(id),
  sessionStorage: {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key),
  },
  fetch() { throw new Error('Artwork cannot issue requests'); },
});
for (const file of ['radio-artwork.js', 'radio.js'])
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/' + file, 'utf8'), context);
const tick = elapsed => {
  now += elapsed;
  const pending = [...frames.values()];
  frames.clear();
  pending.forEach(callback => callback(now));
};
const artwork = vm.runInContext('radioArtwork()', context);
artwork.artworkView = {playlistId: 'one', recordingId: 1, visible: true, moving: true,
  connectedSlot: 0, directionCount: 4};
Object.defineProperty(artwork, 'state', {get() { throw new Error('Session payload leaked'); }});
artwork.initArtwork();
artwork.syncArtworkMotion();
assert.equal(frames.size, 1);
artwork.syncArtworkMotion();
assert.equal(frames.size, 1, 'status updates cannot duplicate the motion loop');
tick(120);
assert.ok(artwork.artworkPhase > 0);
const phase = artwork.artworkPhase;
const before = artwork.waveLine(0).points;
document.hidden = true;
document.dispatchEvent(new Event('visibilitychange'));
assert.equal(frames.size, 0);
assert.equal(artwork.artworkRunning, false);
const seconds = () => (artwork.artworkPhase-phase)*360/Math.PI;
tick(500);
window.dispatchEvent(Object.assign(new Event('playback-levels'), {detail: [
  {recording_id:1, play_id:1, levels:[[0,230,251]]},
]}));
assert(Math.abs(seconds()-.5)<1e-6);
assert.notDeepEqual(artwork.waveLine(0).points,before);
tick(9500);
artwork.artworkView.moving=false;
artwork.syncArtworkMotion();
const paused=artwork.waveLine(0).points;
tick(60000);
artwork.artworkView.moving=true;
artwork.syncArtworkMotion();
assert.deepEqual(artwork.waveLine(0).points,paused);
assert(Math.abs(seconds()-10)<1e-6,'paused time is excluded');
tick(20000);
artwork.artworkView.recordingId=2;
artwork.syncArtworkMotion();
const origin=artwork.waveLine(0).points;
tick(30000);
assert.equal(frames.size,0,'no background rendering');
document.hidden = false;
document.dispatchEvent(new Event('visibilitychange'));
assert(Math.abs(seconds()-60)<1e-6,'each playing interval is counted exactly once');
assert.notDeepEqual(artwork.waveLine(0).points,origin,'the next figure advanced while hidden');
tick(120);
assert(seconds()>60 && seconds()<60.12,'normal cadence resumes immediately');
document.hasFocus=()=>false;
tick(1000);
assert(seconds()>61 && seconds()<61.12,'a throttled unfocused window keeps time');
window.dispatchEvent(new Event('pagehide'));
assert.equal(frames.size, 0);
window.dispatchEvent(new Event('pageshow'));
assert.equal(frames.size, 1);
artwork.artworkView.moving = false;
tick(120);
assert.equal(frames.size, 0, 'the view can pause drawing without a session payload');
artwork.artworkView.moving = true;
artwork.syncArtworkMotion();
const savedPhase = artwork.artworkPhase;
artwork.destroyArtwork();
assert.equal(frames.size, 0);
assert.equal(JSON.parse(storage.get('radio-artwork')).phase, savedPhase);
for (const [target, event] of [[document, 'visibilitychange'], [window, 'pageshow']])
  target.dispatchEvent(new Event(event));
assert.equal(frames.size, 0, 'fragment cleanup detaches listeners that could restart drawing');

// Compose through the real adapter: object spread would freeze these getters
// at the initial dimensions, even though the drawing fields keep changing.
const radio = vm.runInContext('radioHome()', context);
assert.equal(typeof Object.getOwnPropertyDescriptor(radio, 'recordCenter').get, 'function');
const initial = [radio.engravingTransform, radio.waveFrame.width, radio.recordCenter.y];
radio.drawingSpace = {width: 390, historyHeight: 480, gapHeight: 130};
for (const [index, value] of [radio.engravingTransform, radio.waveFrame.width, radio.recordCenter.y].entries())
  assert.notEqual(value, initial[index], 'computed geometry follows viewport measurements');
const center = radio.recordCenter.x;
radio.junctionHub = {...radio.junctionHub, x: 280};
assert.notEqual(radio.recordCenter.x, center);
radio.state = {active: true, playlist_id: 'two', directions: [{slot: 2, active: true}]};
radio.visible = true;
assert.equal(radio.artworkView.playlistId, 'two');
assert.equal(radio.artworkView.connectedSlot, 2);
assert.equal(radio.artworkView.directionCount, 1);
assert.equal(radio.artworkView.moving, true);
radio.visible = false;
assert.equal(radio.artworkView.moving, true,'changing Home panels keeps playback time');
radio.visible = true;
radio.hoveredSlot = 1;
assert.equal(radio.artworkView.connectedSlot, 1);
radio.moveJunction();
assert(Number.isFinite(radio.streamHelix().x));
radio.destroyed = true;
assert.equal(radio.artworkView.moving, false);

const ribbon = vm.runInContext('radioArtwork()', context);
ribbon.artworkView = {connectedSlot: 1, directionCount: 4};
ribbon.moveJunction();
const left = ribbon.junctionX;
ribbon.artworkView.connectedSlot = 2;
ribbon.moveJunction();
for (let i = 0; i < 8; i++) tick(16);
assert(ribbon.junctionX > left + 10 && ribbon.junctionX < ribbon.junctionTarget);
const turning = ribbon.junctionX, velocity = ribbon.junctionVelocity;
ribbon.artworkView.connectedSlot = 1;
ribbon.moveJunction();
assert.equal(ribbon.junctionX, turning, 'a quick reversal cannot teleport the stem');
assert.equal(ribbon.junctionVelocity, velocity, 'retargeting preserves momentum');
assert.equal(frames.size, 1, 'retargeting uses the existing animation');
tick(16);
assert(ribbon.junctionX > turning, 'the ribbon eases through its change of direction');
for (let i = 0; i < 180; i++) {
  tick(16);
  assert(ribbon.junctionX > left - 8 && ribbon.junctionX < 633,
    'the ribbon stays close to its queues during a reversal');
}
assert.equal(ribbon.junctionX, left);
assert.equal(frames.size, 0, 'the motion stops scheduling frames after it settles');
"""
    result = subprocess.run([node, "-e", script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr


def test_artwork_seed_geometry():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required to exercise radio artwork')
    script = r"""
const assert=require('node:assert/strict'), fs=require('node:fs'), vm=require('node:vm');
let seed, saved;
const context=vm.createContext({sessionStorage:{
  getItem:()=>JSON.stringify({playlistId:'air',phase:0,seed}),
  setItem:(_,v)=>saved=JSON.parse(v)
}});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/radio-artwork.js','utf8'),context);
const outlines=new Set();
for(seed=0;seed<24;seed++){
  const model=context.radioArtwork();
  model.artworkView={playlistId:'air'};
  model.waveBounds={width:1800,height:1080};
  model.syncArtworkSession();
  let near=-Infinity, far=Infinity;
  const samples=[];
  for(let i=0;i<14;i++){
    const {points,depth}=model.waveLine(i);
    assert.equal(points.length,1026);
    assert(points.every(Number.isFinite) && depth.every(Number.isFinite));
    assert(points[0]===points.at(-2) && points[1]===points.at(-1) && depth[0]===depth.at(-1));
    near=Math.max(near,...depth);
    far=Math.min(far,...depth);
    samples.push(points[0],points[1],points[512],points[513]);
  }
  assert(near<0 && near-far>20,'each drawing occupies depth behind the record');
  outlines.add(samples.join(','));
  model.pauseArtworkMotion();
}
assert.equal(outlines.size,saved.families);
"""
    subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1], check=True, timeout=15)


def test_strand_profiles_and_record_impacts():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required to exercise radio artwork')
    script = r"""
const assert=require('node:assert/strict'), fs=require('node:fs'), vm=require('node:vm');
const context=vm.createContext({});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/radio-artwork.js','utf8'),context);
const art=context.radioArtwork();
art.artworkView={playlistId:'one'};
art.syncArtworkSession();
art.drawingSpace={width:1120,historyHeight:340,gapHeight:112};
art.waveBounds={width:1800,height:1080};
art.fieldHub={x:900,y:550,r:32};
const profiles=new Set();
for(let tick=0;tick<500;tick++){
  art.artworkPhase=tick/100;
  const {braid,facet,widths}=art.waveInk;
  assert(!(braid && facet));
  assert(widths.every(w=>w>=0 && w<=1) && widths.includes(0));
  if(widths.some(w=>w>.9)) profiles.add(braid?'braid':facet?'facet':'sheet');
}
assert.equal(profiles.size,3);
const hub=art.recordHub;
const disc=()=>({x:100,y:90,vx:3,vy:10,r:10,opacity:1,rotation:[0,0,0,1]});
const loop=new Float32Array([60,100,0,0, 140,100,0,0, 140,170,0,0, 60,170,0,0, 60,100,0,0]);
const solve=(bodies,path=loop.slice(),flex=new Float32Array(10))=>
    context.resolveRecordContacts(bodies,hub,path,[2],flex,4);
const free={...disc(),y:87};
solve([free]);
assert.deepEqual(free,{...disc(),y:87},'no attraction or steering before contact');
const edge={...disc(),rotation:[Math.SQRT1_2,0,0,Math.SQRT1_2]};
solve([edge]);
assert.equal(edge.vy,10,'a tilted record clears the cord until the edge touches');
edge.y=98;
solve([edge]);
assert(edge.vy<0,'the thin edge still rebounds');
const cord=loop.slice(), flex=new Float32Array(10), bounce=disc();
solve([bounce],cord,flex);
assert(bounce.vx===3,'tangential velocity is preserved');
assert(bounce.vy<0 && bounce.y<90 && bounce.y>88);
assert(cord[1]>100 && cord[1]-bounce.y>=11.999);
assert.equal(cord[1],cord[17],'the bend crosses the seam');
assert(flex[1]>0 && flex[5]===0,'the opposite side of the loop is unaffected');
const pair=[disc(),{...disc(),y:73,vy:15}];
solve(pair);
assert(pair[0].y-pair[1].y>=19.99 && pair[0].vy>pair[1].vy);

// Approach a diagonal cord in the live integration, then let it recoil.
art.artworkPhase=0;
void art.recordEchoes;
art.artworkPhase=Math.PI/360;
const body=art.recordEchoes[0];
const speed=Math.hypot(body.vx,body.vy);
const nx=body.vx/speed, ny=body.vy/speed;
const paths=new Float32Array(14*513*4), radii=new Float32Array(14);
const strand=()=>{
  for(let k=0;k<=512;k++){
    const t=k*Math.PI/256;
    paths[4*k]=body.x+nx*(body.r+100-100*Math.cos(t))+ny*100*Math.sin(t);
    paths[4*k+1]=body.y+ny*(body.r+100-100*Math.cos(t))-nx*100*Math.sin(t);
  }
};
strand();
radii[0]=2;
const bounced=art.contactRecords(paths,radii)[0];
assert(bounced.vx*nx+bounced.vy*ny<0);
const atHit=paths.slice(0,2);
radii[0]=0;
strand();
const home=paths.slice(0,2);
art.artworkPhase+=Math.PI/720;
const tilted=art.contactRecords(paths,radii)[0];
const [qx,qy,,qw]=tilted.rotation;
assert(qx && qy && qw<1);
const delta=p=>Math.hypot(p[0]-home[0],p[1]-home[1]);
assert(delta(paths)>0 && delta(paths)<delta(atHit),'cord springs back after release');
const rate=4*Math.atan2(Math.hypot(qx,qy),qw);
assert(rate>0 && rate<=.36,'the impact starts a gentle spin');
for(const angle of [Math.PI/2,Math.PI,Math.PI*1.5,Math.PI*2]){
  art.artworkPhase=(1+angle/rate)*Math.PI/360;
  const q=art.recordEchoes[0].rotation;
  assert(Math.abs(Math.hypot(...q)-1)<1e-9);
  assert(Math.abs(q[3]-Math.cos(angle/2))<1e-8,'spin continues through the back face without a spring');
}
"""
    result = subprocess.run([node, "-e", script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr


def test_record_orbits_fit_available_space_and_resume_the_same_motion():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required to exercise radio artwork')
    script = r"""
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const storage=new Map();
const context=vm.createContext({cancelAnimationFrame(){},sessionStorage:{
  getItem:key=>storage.get(key),setItem:(key,value)=>storage.set(key,value)}});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/radio-artwork.js','utf8'),context);
const artwork=vm.runInContext('radioArtwork()',context);
artwork.artworkView={playlistId:'one'}; artwork.syncArtworkSession();
artwork.drawingSpace={width:1120,historyHeight:340,gapHeight:112};
artwork.waveBounds={width:1800,height:1080};
artwork.fieldHub={x:900,y:550,r:32};
let prev=artwork.recordEchoes, returning=false, escaped=false;
const counts=new Set();
assert(prev[0].x<340 && prev[1].x>1460,'satellites start outside the history panel');
for(let step=1;step<=240;step++) {
  artwork.artworkPhase=step*Math.PI/360;
  for(let i=0;i<14;i++) artwork.waveLine(i);
  const bodies=artwork.recordEchoes;
  counts.add(bodies.filter(b=>b.opacity>.05).length);
  for(const [i,b] of bodies.entries()) {
    assert(Math.hypot(b.x-prev[i].x,b.y-prev[i].y)<=10.801,'orbital speed stays bounded');
    assert(b.z<0 && b.r>0 && b.opacity>=0 && b.opacity<=1);
    if(b.opacity>.1 && Math.hypot(b.x-900,b.y-550)<290) returning=true;
    if(returning && b.opacity>.1 && Math.abs(b.x-900)>600) escaped=true;
  }
  prev=bodies;
}
assert(returning && escaped && counts.size>1,'orbiting records return, escape and vary in number');
const copies=artwork.recordEchoes;
const sameDrawing = require('node:util').isDeepStrictEqual;
artwork.pauseArtworkMotion();
const resumed=vm.runInContext('radioArtwork()',context);
resumed.artworkView={playlistId:'one'};
resumed.drawingSpace=artwork.drawingSpace;
resumed.waveBounds=artwork.waveBounds;
resumed.fieldHub=artwork.fieldHub;
resumed.syncArtworkSession();
assert(sameDrawing(resumed.recordEchoes,copies),'navigation restores the same orbital positions');
"""
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
